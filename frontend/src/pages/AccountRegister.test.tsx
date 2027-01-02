import { act, cleanup as cleanupView, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { Route, Routes, useLocation } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import type { components } from "../api/schema";
import { apiMock, fail, mockApi as mockRequests, ok, type Route as MockRoute } from "../test/api";
import { meQuery } from "../lib/me";
import { sessionOut, accountOut, allocationHistoryOut, allocationOut, taxSalesOut, taxSummaryOut, taxUnsoldOut, linkPreview, transferCandidate, balanceChartRoute, holdingsSummaryOut, mergeOut, performanceOut, portfolioOut, priceStatusOut, splitEntriesOut, tagOut } from "../test/fixtures";
import { renderWithProviders } from "../test/render";
import AccountRegister, { RegisterRow } from "./AccountRegister";
import { savedCandidates } from "../components/register/AddTransaction";
import { connectionOut } from "../test/overview";

/** A checking account's Balance card reads its forecast too (#1144): flat, nothing scheduled. */
type TransactionOut = components["schemas"]["TransactionOut"];

function mockApi(routes: Record<string, MockRoute>, ahead: MockRoute = ok({ items: [], total: 0 })) {
  const list = routes["GET /transactions"];
  if (!list) return mockRequests(routes);
  mockRequests({
    ...routes,
    "GET /transactions": (init) => {
      const route = init.params?.query?.register_section === "ahead" ? ahead : list;
      return typeof route === "function" ? route(init) : route;
    },
  });
}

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
  transfer_editable: false,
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
  clearing_marked: false,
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
    .filter(([path]) => path === "/transactions")
    .map(([, init]) => (init as { params: { query: Record<string, unknown> } }).params.query)
    .filter((query) => query.limit !== 1 && query.register_section !== "ahead");

async function openOverride() {
  mockApi({
    "GET /categories": ok([]),
    "GET /accounts": ok([]),
    "PATCH /transactions/{tx_id}": ok({}),
  });
  const view = renderWithProviders(
    <table>
      <tbody>
        <RegisterRow t={instanceRow()} accountPath="assets.checking" proposed={[]} />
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
          <RegisterRow t={t} accountPath="assets.checking" proposed={[]} />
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
          <RegisterRow t={t} accountPath={accountPath} proposed={[]} />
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

  it("badges a split whose account line still has no bank transaction (#627)", () => {
    names();
    renderRow(splitRow({ split_lines: 3, split_unbacked: true }));
    expect(screen.getByText("no bank transaction yet")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Split (3)" })).toBeInTheDocument();
  });

  it("does not badge a split whose lines are all backed", () => {
    names();
    renderRow(splitRow({ split_lines: 3 }));
    expect(screen.queryByText("no bank transaction yet")).not.toBeInTheDocument();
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
      "GET /accounts/{account_id}/charts/balance": balanceChartRoute,
      "GET /accounts/{account_id}/holdings/summary": ok(holdingsSummaryOut()),
      "GET /holdings/portfolio": ok(portfolioOut()),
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

    await user.type(screen.getByPlaceholderText("Search payee, bank text, memo…"), "starbucks");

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
      "GET /accounts/{account_id}/charts/balance": balanceChartRoute,
      "GET /accounts/{account_id}/holdings/summary": ok(holdingsSummaryOut()),
      "GET /holdings/portfolio": ok(portfolioOut()),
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
    const tab = (name: string) => screen.getByRole("tab", { name });
    expect(tab("All activity")).toHaveAttribute("aria-selected", "true");
    const reads = () =>
      apiMock.GET.mock.calls
        .filter(([path]) => path === "/transactions")
        .map(([, init]) => (init as { params: { query: Record<string, unknown> } }).params.query);
    await waitFor(() => expect(reads().some((q) => q.start === "2026-11-02")).toBe(true));

    // A day ahead stays in All activity so the shared range still applies.
    fireEvent.keyDown(chart, { key: "End" });
    fireEvent.keyDown(chart, { key: "Enter" });
    expect(tab("All activity")).toHaveAttribute("aria-selected", "true");
    expect(screen.getByLabelText("Start date")).toHaveValue("2026-11-04");
    expect(screen.getByLabelText("End date")).toHaveValue("2026-11-04");
    await waitFor(() =>
      expect(reads().some((q) => q.start === "2026-11-04" && q.end === "2026-11-04" && q.register_section === "ahead")).toBe(
        true,
      ),
    );

    // Back to a past day in the same view.
    fireEvent.keyDown(chart, { key: "Home" });
    fireEvent.keyDown(chart, { key: "Enter" });
    expect(tab("All activity")).toHaveAttribute("aria-selected", "true");
    expect(screen.getByLabelText("Start date")).toHaveValue("2026-11-01");
  });

  it("keeps the chart's chosen days and the Dates control in step (#1902)", async () => {
    mockApi({
      "GET /accounts/{account_id}": ok(accountOut({ id: "acct-1" })),
      "GET /accounts/{account_id}/charts/balance": balanceChartRoute,
      "GET /accounts/{account_id}/holdings/summary": ok(holdingsSummaryOut()),
      "GET /holdings/portfolio": ok(portfolioOut()),
      "GET /transactions": ok({ items: [], total: 0, limit: 50, offset: 0 }),
      "GET /matching/transfer-candidates": ok([]),
      "GET /matching/proposed": ok([]),
    });
    const { user } = renderWithProviders(
      <Routes>
        <Route path="/accounts/:accountId" element={<AccountRegister />} />
      </Routes>,
      { route: "/accounts/acct-1?status=upcoming" },
    );
    const chart = await screen.findByRole("img", { name: /^Balance past 3 months/ });
    const start = screen.getByLabelText("Start date");
    const end = screen.getByLabelText("End date");
    // November 1 to 4 across the plot: a day is 232 px, the first at 12.
    const at = (day: number) => ({ pointerType: "mouse", button: 0, clientX: 12 + 232 * (day - 1) });
    const band = () => {
      const rect = screen.queryByTestId("chart-chosen")?.querySelector("rect");
      return rect && [Number(rect.getAttribute("x")), Number(rect.getAttribute("width"))];
    };
    const reads = () =>
      apiMock.GET.mock.calls
        .filter(([path]) => path === "/transactions")
        .map(([, init]) => (init as { params: { query: Record<string, unknown> } }).params.query);
    expect(screen.queryByRole("button", { name: "Clear dates" })).toBeNull();

    // A drag is the register's date filter, read once, in All activity.
    fireEvent.pointerDown(chart, at(1));
    fireEvent.pointerMove(chart, at(2));
    fireEvent.pointerMove(chart, at(3));
    expect(start).toHaveValue("");
    fireEvent.pointerUp(chart, at(3));
    expect(start).toHaveValue("2026-11-01");
    expect(end).toHaveValue("2026-11-03");
    expect(screen.getByRole("tab", { name: "All activity" })).toHaveAttribute("aria-selected", "true");
    await waitFor(() => expect(reads().some((q) => q.start === "2026-11-01" && q.end === "2026-11-03")).toBe(true));
    expect(reads().some((q) => q.end === "2026-11-02")).toBe(false);
    expect(band()).toEqual([12, 580]);

    // Changing the control moves the band; clearing it clears the band.
    fireEvent.change(start, { target: { value: "2026-11-02" } });
    expect(band()).toEqual([128, 464]);
    await user.click(screen.getByRole("button", { name: "Clear dates" }));
    expect(start).toHaveValue("");
    expect(end).toHaveValue("");
    expect(band()).toBeUndefined();

    // Clearing on the chart (a second click on its one day) clears the control.
    for (const value of ["2026-11-02", ""]) {
      fireEvent.pointerDown(chart, at(2));
      fireEvent.pointerUp(chart, at(2));
      fireEvent.click(chart, at(2));
      expect(start).toHaveValue(value);
      expect(end).toHaveValue(value);
    }
    expect(band()).toBeUndefined();
  });
});

describe("All activity and Today (#1840)", () => {
  const table = () => within(screen.getByRole("region", { name: "Account register" }));
  const register = (over: Partial<components["schemas"]["RegisterOut"]> = {}) => ({
    today: "2026-11-12", forecast_days: 30, forecast_state: "ready" as const,
    today_balance: "1000.00", forecast_only_count: 0, today_index: null, ...over,
  });
  const list = (items: TransactionOut[]) => ({
    items, total: items.length, has_more: false, limit: 50, offset: 0,
  });
  const routes = (transactions: MockRoute) => ({
    "GET /accounts": ok([]),
    "GET /accounts/{account_id}": ok(accountOut({ id: "acct-1" })),
    "GET /accounts/{account_id}/charts/balance": balanceChartRoute,
    "GET /categories": ok([]),
    "GET /matching/proposed": ok([]),
    "GET /transactions": transactions,
  });
  const open = (route = "/accounts/acct-1") => renderWithProviders(
    <Routes><Route path="/accounts/:accountId" element={<AccountRegister />} /></Routes>,
    { route },
  );

  it("loads history first and gives the chart and planned rows one look-ahead", async () => {
    const recorded = instanceRow({ id: "recorded", payee: "Grocery Shop", status: "posted", balance: "990.00" });
    const scheduled = instanceRow({
      id: "late",
      payee: "Water bill",
      register_state: "late",
      projected_balance: "945.00",
      projected_balance_date: "2026-11-12",
      schedule: { id: "s-1", name: "Water bill", cadence: "monthly" },
    });
    const future = instanceRow({
      id: "future",
      payee: "Recorded future transfer",
      status: "posted",
      register_state: "future_recorded",
      schedule_id: null,
    });
    let settle = () => {};
    const waiting = new Promise<void>((resolve) => { settle = resolve; });
    mockApi(routes((init) => ok(list(
        init.params?.query?.status?.toString() === "upcoming" ? [scheduled, future] : [recorded],
    ))), async (init) => {
      await waiting;
      const days = Number(init.params?.query?.forecast_days);
      return ok({
        ...list(days ? [future, scheduled] : [future]),
        register: register({
          forecast_days: days,
          forecast_state: days ? "ready" : "off",
          today_balance: "1000.00",
          forecast_only_count: days === 90 ? 2 : 0,
        }),
      });
    });
    const { user } = open();
    expect(await screen.findByText("Grocery Shop")).toBeInTheDocument();
    expect(screen.queryByText("Water bill")).not.toBeInTheDocument();
    settle();
    expect(await table().findByText("Late")).toBeInTheDocument();
    expect(table().getAllByRole("row").slice(1).map((row) => row.textContent)).toEqual([
      expect.stringContaining("Recorded future transfer"),
      expect.stringContaining("Water bill"),
      expect.stringContaining("Today"),
      expect.stringContaining("Grocery Shop"),
    ]);
    expect(table().getByText("Projected").parentElement).toHaveTextContent("$945.00");
    expect(table().getByText(/Planned. Not in the balance yet/).closest("tr")).toHaveClass("bg-muted/35");
    expect(table().getByText(/Recorded. Already in the balance/).closest("tr")).not.toHaveClass("bg-muted/35");
    expect(screen.getByText("2 ahead")).toBeInTheDocument();
    expect(screen.getByText("History 1–1 of 1")).toBeInTheDocument();

    const forecast = within(screen.getByRole("group", { name: "Forecast" }));
    await user.click(forecast.getByRole("button", { name: "90d" }));
    expect(await table().findByText("2 more scheduled transactions in the forecast")).toBeInTheDocument();
    expect(apiMock.GET).toHaveBeenCalledWith("/accounts/{account_id}/charts/balance", {
      params: { path: { account_id: "acct-1" }, query: { history: "3m", forecast: 90 } },
    });
    await user.click(forecast.getByRole("button", { name: "Off" }));
    await waitFor(() => expect(table().queryByText("Late")).not.toBeInTheDocument());
    expect(await table().findByText(/Recorded. Already in the balance/)).toBeInTheDocument();
    await user.click(screen.getByRole("tab", { name: "Upcoming" }));
    expect(await screen.findByText("Late")).toBeInTheDocument();
    expect(screen.queryByText("Projected")).not.toBeInTheDocument();
  });

  it("uses the server's seam on a single oldest-first page and clears it on the next page", async () => {
    const past = instanceRow({ id: "past", payee: "Recorded purchase", status: "posted", balance: "980.00" });
    const late = instanceRow({
      id: "late", payee: "Late payment", register_state: "late", projected_balance: "975.00",
    });
    const future = instanceRow({
      id: "future", date: "2027-01-01", payee: "Future recorded purchase", status: "posted",
      register_state: "future_recorded", projected_balance: null, balance: "960.00", schedule_id: null,
    });
    const fetchAhead = vi.fn(() => ok({ ...list([late]), register: register() }));
    mockApi(routes((init) => {
      const query = init.params?.query;
      if (query?.direction !== "asc") return ok(list([past]));
      return query.offset ? ok({
        ...list([future]), register: register({ today_balance: null }), offset: 50, total: 51,
      }) : ok({
        ...list([past, late]), register: register({ today_index: 1 }), has_more: true, total: 51,
      });
    }), fetchAhead);
    const { user } = open();
    await screen.findByText("Late payment");
    screen.getByRole("region", { name: "Account register" }).scrollTop = 180;
    await user.click(screen.getByRole("button", { name: "Date" }));
    await waitFor(() => expect(table().getAllByRole("row").slice(1).map((row) => row.textContent)).toEqual([
      expect.stringContaining("Recorded purchase"),
      expect.stringContaining("Today"),
      expect.stringContaining("Late payment"),
    ]));
    expect(table().getByText("Projected").parentElement).toHaveTextContent("$975.00");
    expect(screen.getByRole("region", { name: "Account register" }).scrollTop).toBe(0);
    const request = pageQueries().find((query) => query.direction === "asc");
    expect(request).toMatchObject({ register_view: "activity", forecast_days: 30, sort: "date" });
    expect(request).not.toHaveProperty("register_section");
    expect(fetchAhead).toHaveBeenCalledTimes(1);
    screen.getByRole("region", { name: "Account register" }).scrollTop = 180;
    await user.click(screen.getByRole("button", { name: "Next" }));
    expect(await screen.findByText("Future recorded purchase")).toBeInTheDocument();
    expect(table().queryByText("Today")).not.toBeInTheDocument();
    expect(table().queryByText("$960.00")).not.toBeInTheDocument();
    expect(screen.getByRole("region", { name: "Account register" }).scrollTop).toBe(0);
  });

  it("offers the history spelling only when the ahead search also finds no rows", async () => {
    const plan = instanceRow({ id: "plan", payee: "Water bill", register_state: "planned" });
    mockApi(routes((init) => ok({
      ...list([]), did_you_mean: init.params?.query?.q ? "water" : null,
    })), (init) => ok({
      ...list(init.params?.query?.q === "watre" ? [] : [plan]),
      register: register({ forecast_only_count: 2 }),
    }));
    const { user } = open();
    expect(await screen.findByText("Water bill")).toBeInTheDocument();
    expect(screen.getByText("1 ahead")).toBeInTheDocument();
    expect(screen.getByText("History 0")).toBeInTheDocument();
    expect(screen.queryByText("0 transactions")).not.toBeInTheDocument();
    const search = screen.getByRole("searchbox", { name: "Search transactions" });
    fireEvent.change(search, { target: { value: "wate" } });
    await waitFor(() => expect(pageQueries().some((query) => query.q === "wate")).toBe(true));
    expect(await screen.findByText("Water bill")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "water" })).not.toBeInTheDocument();
    fireEvent.change(search, { target: { value: "watre" } });
    const suggestion = await screen.findByRole("button", { name: "water" });
    expect(screen.getByText(/No transactions match/)).toBeInTheDocument();
    expect(table().getByText("2 more scheduled transactions in the forecast")).toBeInTheDocument();
    await user.click(suggestion);
    expect(search).toHaveValue("water");
  });

  it.each(["scroll", "focus", "selection"])("keeps the history in place after a delayed forecast when the person moves by %s", async (move) => {
    const past = instanceRow({ id: "past", payee: "Recent purchase", status: "posted" });
    const plan = instanceRow({ id: "plan", payee: "Future payment", register_state: "planned" });
    let settle = () => {};
    let arrived = false;
    const waiting = new Promise<void>((resolve) => { settle = resolve; });
    mockApi(routes(ok(list([past]))), async () => {
      await waiting;
      return ok({ ...list([plan]), register: register() });
    });
    const { user } = open();
    const history = await screen.findByText("Recent purchase");
    const viewport = screen.getByRole("region", { name: "Account register" });
    const line = table().getByText("Today").closest("tr")!;
    Object.defineProperty(line, "offsetTop", { get: () => arrived ? 100 : 0 });
    if (move === "scroll") {
      fireEvent.wheel(viewport, { deltaY: 120 });
      viewport.scrollTop = 120;
      fireEvent.scroll(viewport);
    } else if (move === "focus") {
      fireEvent.focusIn(within(history.closest("tr")!).getByRole("button", { name: /More actions/ }));
    } else {
      await user.click(screen.getByRole("button", { name: "Select" }));
      fireEvent.click(within(history.closest("tr")!).getByRole("checkbox"));
    }
    arrived = true;
    settle();
    expect(await table().findByText("Future payment")).toBeInTheDocument();
    expect(viewport.scrollTop).toBe(move === "scroll" ? 220 : 100);
  });

  it("keeps a linked history row in view after the delayed ahead rows arrive", async () => {
    const past = instanceRow({ id: "past", payee: "Linked purchase", status: "posted" });
    const plans = Array.from({ length: 12 }, (_, i) => instanceRow({
      id: `plan-${i}`, payee: `Planned payment ${i}`, register_state: "planned",
    }));
    let settle = () => {};
    const waiting = new Promise<void>((resolve) => { settle = resolve; });
    mockApi(routes(ok(list([past]))), async () => {
      await waiting;
      return ok({ ...list(plans), register: register() });
    });
    const original = Element.prototype.scrollIntoView;
    const reveal = vi.fn(function (this: Element) {
      const viewport = this.closest<HTMLElement>('[aria-label="Account register"]');
      if (viewport) viewport.scrollTop = viewport.querySelector("#transaction-plan-0") ? 560 : 20;
    });
    Element.prototype.scrollIntoView = reveal;
    try {
      open("/accounts/acct-1?transaction=past");
      const row = (await screen.findByText("Linked purchase")).closest("tr");
      const viewport = screen.getByRole("region", { name: "Account register" });
      await waitFor(() => expect(viewport.scrollTop).toBe(20));
      settle();
      await screen.findByText("Planned payment 0");
      expect(reveal.mock.contexts).toEqual([row, row]);
      expect(viewport.scrollTop).toBe(560);
    } finally {
      Element.prototype.scrollIntoView = original;
    }
  });

  it("reopens at Today after changing Forecast even when the old list clamps its scroll position", async () => {
    const past = instanceRow({ id: "past", payee: "Recent purchase", status: "posted" });
    const plan = instanceRow({ id: "plan", payee: "Near payment", register_state: "planned" });
    const farther = instanceRow({ id: "far", payee: "Farther payment", register_state: "planned" });
    let settle = () => {};
    let arrived = false;
    const waiting = new Promise<void>((resolve) => { settle = resolve; });
    mockApi(routes(ok(list([past]))), async (init) => {
      if (init.params?.query?.forecast_days !== 90) {
        return ok({ ...list([plan]), register: register() });
      }
      await waiting;
      return ok({ ...list([farther, plan]), register: register({ forecast_days: 90 }) });
    });
    const { user } = open();
    await screen.findByText("Near payment");
    const viewport = screen.getByRole("region", { name: "Account register" });
    const line = table().getByText("Today").closest("tr")!;
    Object.defineProperty(line, "offsetTop", { get: () => arrived ? 250 : 60 });
    fireEvent.wheel(viewport, { deltaY: 120 });
    viewport.scrollTop = 120;
    fireEvent.scroll(viewport);
    await user.click(screen.getByRole("button", { name: "90d" }));
    await waitFor(() => expect(screen.queryByText("Near payment")).not.toBeInTheDocument());
    viewport.scrollTop = 0;
    fireEvent.scroll(viewport);
    arrived = true;
    settle();
    expect(await screen.findByText("Farther payment")).toBeInTheDocument();
    expect(viewport.scrollTop).toBe(250);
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
      "GET /accounts/{account_id}/charts/balance": balanceChartRoute,
      "GET /accounts/{account_id}/holdings/summary": ok(holdingsSummaryOut()),
      "GET /holdings/portfolio": ok(portfolioOut()),
      "GET /accounts/{account_id}/positions": ok([]),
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
    expect(lastQuery("/accounts/{account_id}/charts/balance")).toEqual({ history: "6m", forecast: 90 });
    // A link from before the views: `expected` opens Upcoming (#1186).
    expect(screen.getByRole("tab", { name: "Upcoming" })).toHaveAttribute("aria-selected", "true");

    await user.click(within(screen.getByRole("group", { name: "Forecast" })).getByRole("button", { name: "1Y" }));
    expect(screen.getByTestId("search")).toHaveTextContent("?status=expected&history=6m&forecast=365");
    await waitFor(() => expect(lastQuery("/accounts/{account_id}/charts/balance")).toEqual({ history: "6m", forecast: 365 }));

    // Back at the type's defaults, the parameters leave the address.
    await user.click(within(screen.getByRole("group", { name: "History" })).getByRole("button", { name: "3M" }));
    await user.click(within(screen.getByRole("group", { name: "Forecast" })).getByRole("button", { name: "30d" }));
    expect(screen.getByTestId("search")).toHaveTextContent(/^\?status=expected$/);
  });

  it("opens a non-cash account at the server's default forecast", async () => {
    routes(accountOut({ id: "acct-1", type: "brokerage" }));
    open("/accounts/acct-1");
    await screen.findByRole("img", { name: /^Balance past year/ });
    expect(lastQuery("/accounts/{account_id}/charts/balance")).toEqual({ history: "1y", forecast: 30 });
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
      "GET /accounts/{account_id}/charts/balance": balanceChartRoute,
      "GET /accounts/{account_id}/holdings/summary": ok(holdingsSummaryOut()),
      "GET /holdings/portfolio": ok(portfolioOut()),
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
    const session = sessionOut({ scopes: admin ? ["admin"] : ["read"] });
    view.queryClient.setQueryData(meQuery.queryKey, session);
    return view;
  };

  it("opens a brokerage account on Holdings, with Edit positions only when its holdings are entered in Purser", async () => {
    registerRoutes(
      accountOut({ id: "acct-b", type: "brokerage", path: "assets.broker", holdings_source: "manual" }),
    );
    const { user } = render(false);
    expect(await screen.findByRole("tab", { name: "Holdings" })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByRole("tab", { name: "Register" })).toHaveAttribute("aria-selected", "false");
    await user.click(await screen.findByRole("button", { name: "Edit positions" }));
    expect(await screen.findByText(/No positions yet/)).toBeInTheDocument();
    expect(screen.queryByPlaceholderText("Search payee, bank text, memo…")).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Back to holdings" }));
    await user.click(screen.getByRole("tab", { name: "Register" }));
    expect(await screen.findByPlaceholderText("Search payee, bank text, memo…")).toBeInTheDocument();
  });

  it("shows the account's Performance between Holdings and Register, broken down by holding (#1344)", async () => {
    registerRoutes(accountOut({ id: "acct-b", type: "brokerage", path: "assets.broker" }));
    const scoped = performanceOut({ scope: { kind: "account", account_id: "acct-b", account_ids: ["acct-b"] } });
    mockApi({
      "GET /prices/status": ok(priceStatusOut()),
      "GET /investments/performance": (init) => ok(init.params?.query?.breakdown === "holding"
        ? {
          ...scoped,
          rows: [
            { kind: "holding", key: "AAAA", name: "Example Fund", start_value: "9000.0000", money_added: "6000.0000",
              gain: "1100.0000", end_value: "16100.0000", return: { value: "7.90", basis: "whole_period" },
              vs_benchmark_points: "-1.50", account_id: "acct-b" },
            { kind: "other", key: "other", name: "Cash and other", start_value: "1000.0000", money_added: "0.0000",
              gain: "134.5600", end_value: "1134.5600" },
          ],
        }
        : scoped),
    });
    const { user } = render(false);
    const tablist = await screen.findByRole("tablist", { name: "Account" });
    expect(within(tablist).getAllByRole("tab").map((t) => t.textContent)).toEqual(["Holdings", "Performance", "Allocation", "Register"]);
    await user.click(screen.getByRole("tab", { name: "Performance" }));
    expect(screen.getByRole("tabpanel")).toHaveAttribute("aria-labelledby", "account-performance-tab");
    // The tab draws its own value chart: the Balance card steps aside.
    expect(screen.queryByRole("region", { name: "Balance" })).not.toBeInTheDocument();
    const summary = await screen.findByRole("region", { name: "Summary" });
    expect(summary).toHaveTextContent("Your gain+$1,234.56after $6,000.00 you added");
    const table = await screen.findByRole("table", { name: "Who did the work" });
    expect(within(table).getByRole("link", { name: "AAAA" })).toHaveAttribute("href", "/accounts/acct-b/holdings/AAAA");
    expect(table).toHaveTextContent("Cash and other");
    // By holding or asset class: an account is one row by account or by tax type.
    expect(within(screen.getByRole("group", { name: "Breakdown" })).getAllByRole("button").map((b) => b.textContent))
      .toEqual(["By holding", "By asset class"]);
    const asked = apiMock.GET.mock.calls.filter(([path]) => path === "/investments/performance")
      .map(([, init]) => (init as { params: { query: Record<string, unknown> } }).params.query);
    expect(asked).toContainEqual({ account: "acct-b", period: "1y", chart: true });
    expect(asked).toContainEqual({ account: "acct-b", period: "1y", breakdown: "holding" });
  });

  it("shows the account's Allocation without the location grid, on the as-of day (#1345)", async () => {
    registerRoutes(accountOut({ id: "acct-b", type: "brokerage", path: "assets.broker" }));
    mockApi({ "GET /investments/allocation": ok(allocationOut()), "GET /investments/allocation/history": ok(allocationHistoryOut()) });
    const { user } = render(false);
    fireEvent.change(await screen.findByLabelText("As of"), { target: { value: "2026-06-30" } });
    await user.click(screen.getByRole("tab", { name: "Allocation" }));
    expect(screen.getByRole("tabpanel")).toHaveAttribute("aria-labelledby", "account-allocation-tab");
    expect(await screen.findByRole("region", { name: "Asset mix" })).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Where each class sits" })).not.toBeInTheDocument();
    expect(apiMock.GET).toHaveBeenCalledWith("/investments/allocation", {
      params: { query: { account: "acct-b", as_of: "2026-06-30" } },
    });
  });

  it("shows a taxable account's Tax tab for that account and its year (#1346)", async () => {
    registerRoutes(accountOut({ id: "acct-b", type: "brokerage", path: "assets.broker", tax_treatment: "taxable" }));
    mockApi({
      "GET /investments/allocation": ok(allocationOut()),
      "GET /investments/allocation/history": ok(allocationHistoryOut()),
      "GET /investments/tax": ok(taxSummaryOut({ left_out: [] })),
      "GET /investments/tax/sales": ok(taxSalesOut()),
      "GET /investments/tax/unsold": ok(taxUnsoldOut()),
    });
    const { user } = render(false);
    const tablist = await screen.findByRole("tablist", { name: "Account" });
    expect(within(tablist).getAllByRole("tab").map((t) => t.textContent))
      .toEqual(["Holdings", "Performance", "Allocation", "Tax", "Register"]);
    await user.click(screen.getByRole("tab", { name: "Tax" }));
    expect(screen.getByRole("tabpanel")).toHaveAttribute("aria-labelledby", "account-tax-tab");
    expect(await screen.findByRole("region", { name: "Tax figures" })).toBeInTheDocument();
    expect(apiMock.GET).toHaveBeenCalledWith("/investments/tax", { params: { query: { account: "acct-b" } } });
    await user.click(screen.getByRole("button", { name: "2025" }));
    await waitFor(() => expect(apiMock.GET).toHaveBeenCalledWith("/investments/tax", {
      params: { query: { account: "acct-b", year: 2025 } },
    }));
    // Leaving the tab drops the year: coming back reads this year.
    await user.click(screen.getByRole("tab", { name: "Allocation" }));
    await user.click(screen.getByRole("tab", { name: "Tax" }));
    await screen.findByRole("region", { name: "Tax figures" });
    const asked = apiMock.GET.mock.calls.filter(([path]) => path === "/investments/tax").map(([, init]) => init?.params?.query);
    expect(asked.at(-1)).toEqual({ account: "acct-b" });
  });

  it("has no Tax tab on an account that is not taxable, even when asked (#1346)", async () => {
    registerRoutes(accountOut({ id: "acct-b", type: "brokerage", path: "assets.broker", tax_treatment: "tax_free" }));
    const view = renderWithProviders(
      <Routes>
        <Route path="/accounts/:accountId" element={<AccountRegister />} />
      </Routes>,
      { route: "/accounts/acct-b?tab=tax" },
    );
    view.queryClient.setQueryData(meQuery.queryKey, sessionOut({ scopes: ["read"] }));
    const tablist = await screen.findByRole("tablist", { name: "Account" });
    expect(within(tablist).queryByRole("tab", { name: "Tax" })).not.toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "Holdings" })).toHaveAttribute("aria-selected", "true");
    expect(apiMock.GET.mock.calls.some(([path]) => path === "/investments/tax")).toBe(false);
  });

  it("carries the Holdings tab's as-of day into the account's Performance tab (#1344)", async () => {
    registerRoutes(accountOut({ id: "acct-b", type: "brokerage", path: "assets.broker" }));
    mockApi({
      "GET /prices/status": ok(priceStatusOut()),
      "GET /investments/performance": ok(performanceOut({ scope: { kind: "account", account_id: "acct-b", account_ids: ["acct-b"] } })),
    });
    const { user } = render(false);
    fireEvent.change(await screen.findByLabelText("As of"), { target: { value: "2026-06-30" } });
    await waitFor(() => expect(apiMock.GET).toHaveBeenCalledWith("/holdings/portfolio", {
      params: { query: { account: "acct-b", as_of: "2026-06-30" } },
    }));
    await user.click(screen.getByRole("tab", { name: "Performance" }));
    // The Performance tab opens Custom with that day as its end.
    expect(await screen.findByLabelText("To")).toHaveValue("2026-06-30");
    await waitFor(() => expect(apiMock.GET).toHaveBeenCalledWith("/investments/performance", {
      params: { query: { account: "acct-b", period: "1y", end: "2026-06-30", chart: true } },
    }));
  });

  it("offers Rename in the account options and names the browser tab after the account", async () => {
    registerRoutes(accountOut({ id: "acct-b", name: "Brokerage", type: "brokerage", path: "assets.broker" }));
    const { user } = render(false);
    await chooseAccountOption(user, "Rename…");
    expect(screen.getByRole("textbox", { name: "Account name" })).toHaveValue("Brokerage");
    await waitFor(() => expect(document.title).toBe("Brokerage · Purser"));
  });

  it("writes the chosen tab to the address, and a reload opens it", async () => {
    registerRoutes(accountOut({ id: "acct-b", type: "brokerage", path: "assets.broker" }));
    const { user } = renderWithProviders(
      <Routes>
        <Route path="/accounts/:accountId" element={<><AccountRegister /><SearchProbe /></>} />
      </Routes>,
      { route: "/accounts/acct-b" },
    );
    await user.click(await screen.findByRole("tab", { name: "Register" }));
    expect(screen.getByTestId("search")).toHaveTextContent("?tab=register");
    expect(screen.getByRole("tabpanel")).toHaveAttribute("aria-labelledby", "account-register-tab");
    cleanupView();
    registerRoutes(accountOut({ id: "acct-b", type: "brokerage", path: "assets.broker" }));
    renderWithProviders(
      <Routes><Route path="/accounts/:accountId" element={<AccountRegister />} /></Routes>,
      { route: "/accounts/acct-b?tab=register" },
    );
    expect(await screen.findByRole("tab", { name: "Register" })).toHaveAttribute("aria-selected", "true");
  });

  it("offers no Edit positions on a feed-sourced account", async () => {
    registerRoutes(accountOut({ id: "acct-b", type: "brokerage", path: "assets.broker" }));
    render(false);
    expect(await screen.findByRole("tab", { name: "Holdings" })).toHaveAttribute("aria-selected", "true");
    expect(await screen.findByText("AAAA")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Edit positions" })).not.toBeInTheDocument();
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
    expect(await screen.findByPlaceholderText("Search payee, bank text, memo…")).toBeInTheDocument();
    expect(screen.queryByLabelText("Holdings source")).not.toBeInTheDocument();
  });
});

describe("AccountRegister statement closing day (#674)", () => {
  const card = accountOut({ type: "credit_card", path: "liabilities.card" });
  const routes = () =>
    mockApi({
      "GET /accounts/{account_id}": ok(card),
      "GET /accounts/{account_id}/charts/balance": balanceChartRoute,
      "GET /accounts/{account_id}/holdings/summary": ok(holdingsSummaryOut()),
      "GET /holdings/portfolio": ok(portfolioOut()),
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
      "GET /accounts/{account_id}/charts/balance": balanceChartRoute,
      "GET /accounts/{account_id}/holdings/summary": ok(holdingsSummaryOut()),
      "GET /holdings/portfolio": ok(portfolioOut()),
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
    // Nothing says the floor is not set (#1489).
    expect(await screen.findByRole("button", { name: "Account options" })).toBeInTheDocument();
    expect(screen.queryByText(/minimum balance/i)).toBeNull();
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
    expect((await screen.findByText("Minimum balance", { selector: "dt" })).nextElementSibling).toHaveTextContent(
      "$500.00",
    );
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
    registerRoutes(accountOut());
    const { user } = render();
    await chooseAccountOption(user, "Set minimum balance…");
    const input = screen.getByLabelText("Minimum balance");
    await user.type(input, "five hundred");
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    expect(screen.getByText(/Enter an amount such as 500.00/)).toBeInTheDocument();
    await user.clear(input);
    await user.type(input, "-4500.12345");
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    expect(apiMock.PATCH).not.toHaveBeenCalled();
  });

  it("offers no floor on an account type it does not apply to", async () => {
    registerRoutes(accountOut({ type: "loan", path: "liabilities.mortgage" }));
    mockApi({ "GET /accounts/{account_id}/loan-terms": ok(null) });
    const { user } = render();
    expect(await screen.findByPlaceholderText("Search payee, bank text, memo…")).toBeInTheDocument();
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

  // A pair with an inbox card is the row's own `transfer_card` (decision
  // 417); one without is a pair a save just answered (decision 242).
  function renderRow(candidate: ReturnType<typeof transferCandidate>) {
    const t = bankRow();
    if (candidate.suggestion_id) {
      t.transfer_card = {
        ...candidate,
        suggestion_id: candidate.suggestion_id,
        outgoing_date: candidate.outgoing_date ?? "2026-11-15",
        incoming_date: candidate.incoming_date ?? "2026-11-16",
      };
    }
    return renderWithProviders(
      <table>
        <tbody>
          <RegisterRow
            t={t}
            accountPath="assets.checking"
            savedPairs={candidate.suggestion_id ? [] : [candidate]}
            proposed={[]}
          />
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

    expect(screen.getByRole("button", { name: "Link transfer…" })).toBeInTheDocument();
    expect(screen.getByText("Recommended transfer")).toHaveTextContent(/bank text THANK YOU FOR YOUR REMITTANCE/);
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
          <RegisterRow t={tradeRow} accountPath="assets.plan" proposed={[]} />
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
          <RegisterRow t={change} accountPath="assets.house" proposed={[]} />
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
          <RegisterRow t={putIn} accountPath="assets.house" proposed={[]} />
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
      "GET /accounts/{account_id}/bank-feed": ok({
        ...bankFeed, feed_cost_basis: "total", cost_basis_preview: {
          illustration: true, currency: "USD", shares: "10", reported_cost: "50", market_value: "600",
          total_cost: "50", total_gain: "550", per_share_cost: "500", per_share_gain: "100",
        },
      }),
      "GET /accounts/{account_id}/charts/balance": balanceChartRoute,
      "GET /accounts/{account_id}/holdings/summary": ok(holdingsSummaryOut()),
      "GET /holdings/portfolio": ok(portfolioOut()),
      "GET /accounts/{account_id}/positions": ok([]),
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
    const session = sessionOut({ scopes: ["admin"] });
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

  const bankFeed = {
    state: "connected", provider: "simplefin", institution: "Example Bank", account_name: "Checking",
    last_success_at: "2026-01-05T12:00:00Z", connection_id: "conn-1", cause: null, message: null,
    recovery: null, can_manage: true, feed_start: null, proposed_feed_start: null, feed_invert: false,
    eligible_accounts: [], feed_cost_basis: null,
    amount_preview: { illustration: true, currency: "USD", bank_amount: "-25", keep_amount: "-25", reverse_amount: "25" },
    cost_basis_preview: null,
  } as const;

  it("lets an admin flip a synced account's feed sign, from a sign change's link (#638)", async () => {
    const account = accountOut({
      id: "acct-c",
      type: "checking",
      path: "assets.checking",
      connection_id: "conn-1",
      feed_provider: "simplefin",
      feed_invert: false,
    });
    mockApi({
      "GET /accounts/{account_id}": ok(account),
      "GET /accounts/{account_id}/bank-feed": ok(bankFeed),
      "GET /accounts/{account_id}/charts/balance": balanceChartRoute,
      "GET /connections": ok([
        { id: "conn-1", provider: "simplefin", status: "active", created_at: "2026-01-05T12:00:00Z", last_fetch_at: null },
      ]),
      "GET /transactions": ok({ items: [], total: 0, limit: 50, offset: 0 }),
      "GET /matching/transfer-candidates": ok([]),
      "GET /matching/proposed": ok([]),
      "PATCH /accounts/{account_id}": ok({ ...account, feed_invert: true }),
      "GET /merges": ok([]),
    });
    const view = renderWithProviders(
      <Routes>
        <Route path="/accounts/:accountId" element={<AccountRegister />} />
      </Routes>,
      { route: "/accounts/acct-c?feed_settings=1" },
    );
    const session = sessionOut({ scopes: ["admin"] });
    view.queryClient.setQueryData(meQuery.queryKey, session);
    const reverse = await screen.findByRole("radio", { name: "Reverse amounts" });
    expect(screen.getByRole("button", { name: "Bank feed" })).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByText("Last successful update")).toBeVisible();
    await view.user.click(reverse);
    expect(screen.getByText(/Register \+\$25/)).toBeVisible();
    expect(apiMock.PATCH).not.toHaveBeenCalled();
    await view.user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(apiMock.PATCH).toHaveBeenCalledWith("/accounts/{account_id}", {
        params: { path: { account_id: "acct-c" } },
        body: { feed_invert: true },
      }),
    );
  });

  it("lets an admin say how a brokerage feed sends its cost basis (#1325)", async () => {
    const account = accountOut({
      id: "acct-e",
      name: "Brokerage",
      type: "brokerage",
      path: "assets.brokerage",
      connection_id: "conn-1",
      feed_provider: "simplefin",
    });
    mockApi({
      "GET /accounts/{account_id}": ok(account),
      "GET /accounts/{account_id}/bank-feed": ok({
        ...bankFeed, feed_cost_basis: "total", cost_basis_preview: {
          illustration: true, currency: "USD", shares: "10", reported_cost: "50", market_value: "600",
          total_cost: "50", total_gain: "550", per_share_cost: "500", per_share_gain: "100",
        },
      }),
      "GET /accounts/{account_id}/charts/balance": balanceChartRoute,
      "GET /connections": ok([
        { id: "conn-1", provider: "simplefin", status: "active", created_at: "2026-01-05T12:00:00Z", last_fetch_at: null },
      ]),
      "GET /transactions": ok({ items: [], total: 0, limit: 50, offset: 0 }),
      "GET /matching/transfer-candidates": ok([]),
      "GET /matching/proposed": ok([]),
      "PATCH /accounts/{account_id}": ok({ ...account, feed_cost_basis: "per_share" }),
      "GET /accounts/{account_id}/holdings/summary": ok(holdingsSummaryOut()),
      "GET /holdings/portfolio": ok(portfolioOut()),
      "GET /accounts/{account_id}/positions": ok([]),
      "GET /merges": ok([]),
    });
    const view = renderWithProviders(
      <Routes>
        <Route path="/accounts/:accountId" element={<AccountRegister />} />
      </Routes>,
      { route: "/accounts/acct-e?feed_settings=1" },
    );
    const session = sessionOut({ scopes: ["admin"] });
    view.queryClient.setQueryData(meQuery.queryKey, session);
    const select = await screen.findByLabelText("Ambiguous costs");
    expect(select).toHaveValue("total");
    await view.user.selectOptions(select, "per_share");
    expect(screen.getByText(/\$500.00 cost basis/)).toBeVisible();
    await view.user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(apiMock.PATCH).toHaveBeenCalledWith("/accounts/{account_id}", {
        params: { path: { account_id: "acct-e" } },
        body: { feed_cost_basis: "per_share" },
      }),
    );
  });

  it("offers no cost basis setting on a bank account's feed", async () => {
    const account = accountOut({ id: "acct-f", type: "checking", connection_id: "conn-1", feed_provider: "simplefin" });
    mockApi({
      "GET /accounts/{account_id}": ok(account),
      "GET /accounts/{account_id}/bank-feed": ok(bankFeed),
      "GET /accounts/{account_id}/charts/balance": balanceChartRoute,
      "GET /connections": ok([
        { id: "conn-1", provider: "simplefin", status: "active", created_at: "2026-01-05T12:00:00Z", last_fetch_at: null },
      ]),
      "GET /transactions": ok({ items: [], total: 0, limit: 50, offset: 0 }),
      "GET /matching/transfer-candidates": ok([]),
      "GET /matching/proposed": ok([]),
      "GET /merges": ok([]),
    });
    const view = renderWithProviders(
      <Routes>
        <Route path="/accounts/:accountId" element={<AccountRegister />} />
      </Routes>,
      { route: "/accounts/acct-f?feed_settings=1" },
    );
    const session = sessionOut({ scopes: ["admin"] });
    view.queryClient.setQueryData(meQuery.queryKey, session);
    await screen.findByRole("radio", { name: "Keep bank amounts" });
    expect(screen.queryByLabelText("Ambiguous costs")).not.toBeInTheDocument();
  });

  it("shows no feed sign setting on an account with no feed", async () => {
    const account = accountOut({ id: "acct-d", type: "checking", connection_id: null });
    mockApi({
      "GET /accounts/{account_id}": ok(account),
      "GET /accounts/{account_id}/charts/balance": balanceChartRoute,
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
    const session = sessionOut({ scopes: ["admin"] });
    view.queryClient.setQueryData(meQuery.queryKey, session);
    expect(await screen.findByText("Balance", { selector: "p" })).toBeInTheDocument();
    expect(
      screen.queryByRole("radio", { name: "Keep bank amounts" }),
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
      "GET /accounts/{account_id}/charts/balance": balanceChartRoute,
      "GET /accounts/{account_id}/holdings/summary": ok(holdingsSummaryOut()),
      "GET /holdings/portfolio": ok(portfolioOut()),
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
      register_view: "activity",
      register_section: "history",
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
    // A badge under the payee; its reason is the tooltip (an Explainer, #1114)
    // and, for a screen reader, part of its name (#824). Status is no longer
    // a column.
    const badges = table.getAllByText(/^Needs review/);
    expect(badges).toHaveLength(2);
    expect(badges[0]).toHaveTextContent("Needs review: no category");
    expect(badges[1]).toHaveTextContent(/^Needs review: reconciliation adjustment\. The difference a reconcile posted\./);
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
          <RegisterRow t={adjustment} accountPath="assets.checking" proposed={[]} />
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
    // The category changes in the same register row and keeps its undo state.
    let rows = [posted()];
    const confirm = vi.spyOn(window, "confirm");
    mockApi({
      "GET /categories": ok(CATEGORIES),
      "GET /accounts": ok([]),
      "GET /accounts/{account_id}": ok(accountOut()),
      "GET /accounts/{account_id}/charts/balance": balanceChartRoute,
      "GET /accounts/{account_id}/holdings/summary": ok(holdingsSummaryOut()),
      "GET /holdings/portfolio": ok(portfolioOut()),
      "GET /transactions": () => ok({ items: rows, total: rows.length, limit: 50, offset: 0 }),
      "GET /matching/transfer-candidates": ok([]),
      "GET /matching/proposed": ok([]),
      "PATCH /transactions/{tx_id}": (init) => {
        const id = init.params?.path?.tx_id;
        const category = (init.body as { category: string }).category;
        const next = posted({ id: String(id), category_path: category });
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
      params: { path: { tx_id: "tx-orig" } },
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
      "GET /accounts/{account_id}/charts/balance": balanceChartRoute,
      "GET /accounts/{account_id}/holdings/summary": ok(holdingsSummaryOut()),
      "GET /holdings/portfolio": ok(portfolioOut()),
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
      "GET /accounts/{account_id}/charts/balance": balanceChartRoute,
      "GET /accounts/{account_id}/holdings/summary": ok(holdingsSummaryOut()),
      "GET /holdings/portfolio": ok(portfolioOut()),
      "GET /transactions": () => ok({ items: rows, total: rows.length, limit: 50, offset: 0 }),
      "GET /matching/transfer-candidates": ok([]),
      "GET /matching/proposed": ok([]),
      "PATCH /transactions/{tx_id}": (init) => {
        if ((init.body as { category: string }).category === "expenses.groceries") return fail(422, "The account is closed.");
        rows = [posted({ id: "tx-orig", category_path: "expenses.dining" })];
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
    expect(await screen.findByText("The account is closed.")).toBeInTheDocument();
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
      "GET /accounts/{account_id}/charts/balance": balanceChartRoute,
      "GET /accounts/{account_id}/holdings/summary": ok(holdingsSummaryOut()),
      "GET /holdings/portfolio": ok(portfolioOut()),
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
      // A brokerage account opens on Holdings (#1343): these are about its register.
      { route: `/accounts/${account.id}?tab=register` },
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
    [{ outcome: "skipped", reason: "its account is closed (reopen it first)" }, "Not sent to the AI: its account is closed (reopen it first)."],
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

  it("shows the transfer outcome without a new category", async () => {
    mockApi({
      "POST /categorize/ask": answer({
        outcome: "transfer",
        category: "expenses.dining",
        suggested_category: "transfer",
        confidence: 0.93,
      }),
    });
    const { user } = renderRow(flat());
    await recategorize(user);
    await waitFor(() =>
      expect(screen.getByRole("status")).toHaveTextContent(
        "AI identified a possible transfer. Category unchanged.",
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
    // The same row carries the model's answer and Undo.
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
      "GET /accounts/{account_id}/charts/balance": balanceChartRoute,
      "GET /accounts/{account_id}/holdings/summary": ok(holdingsSummaryOut()),
      "GET /holdings/portfolio": ok(portfolioOut()),
      "GET /transactions": () => ok({ items: rows, total: rows.length, limit: 50, offset: 0 }),
      "GET /matching/transfer-candidates": ok([]),
      "GET /matching/proposed": ok([]),
      "POST /categorize/ask": () => {
        rows = [flat({ id: "tx-orig", status: "posted", category_path: "expenses.groceries" })];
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
              current_id: "tx-orig",
            },
          ],
        });
      },
      "PATCH /transactions/{tx_id}": ok(flat({ id: "tx-orig", status: "posted" })),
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
      params: { path: { tx_id: "tx-orig" } },
      body: { category: "expenses.dining", account: "assets.checking" },
    });
  });

  it("offers nothing on the register while AI categorization is off", async () => {
    mockApi({
      "GET /categories": ok(CATEGORIES),
      "GET /accounts": ok([]),
      "GET /accounts/{account_id}": ok(accountOut()),
      "GET /accounts/{account_id}/charts/balance": balanceChartRoute,
      "GET /accounts/{account_id}/holdings/summary": ok(holdingsSummaryOut()),
      "GET /holdings/portfolio": ok(portfolioOut()),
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
  const SAVINGS_FED = accountOut({ id: "a-2", name: "Savings", path: "assets.savings", type: "savings", connection_id: "conn-1", feed_provider: "simplefin" });
  const CASH = accountOut({ id: "a-3", name: "Wallet", path: "assets.wallet", type: "cash" });
  const LOAN_FED = accountOut({ id: "a-5", name: "Car Loan", path: "liabilities.car_loan", type: "loan", connection_id: "conn-1", feed_provider: "simplefin" });
  const handEntry = instanceRow({
    id: "tx-hand",
    payee: "Book Shop",
    description: null,
    status: "pending",
    origin: "human",
    schedule_id: null,
    amount: "-55.0000",
    balance: null,
    category_path: "expenses.groceries",
    transfer_account_path: null,
    is_transfer: false,
  });

  function register(
    account: ReturnType<typeof accountOut>,
    rows: TransactionOut[] = [],
    route?: string,
    routes: Parameters<typeof mockApi>[0] = {},
  ) {
    mockApi({
      "GET /categories": ok(CATEGORIES),
      "GET /accounts": ok([account, SAVINGS_FED, CASH, LOAN_FED]),
      "GET /accounts/{account_id}": ok(account),
      "GET /accounts/{account_id}/charts/balance": balanceChartRoute,
      "GET /connections": ok([]),
      "GET /transactions": ok({ items: rows, total: rows.length, limit: 50, offset: 0 }),
      "GET /matching/transfer-candidates": ok([]),
      "GET /matching/proposed": ok([]),
      "POST /transactions": ok(handEntry, 201),
      "POST /transactions/transfer": ok(handEntry, 201),
      // A fed account reads its waiting split entries (#1042): none here.
      "GET /merges": ok([]),
      ...routes,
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

  it("saves a due entry on a fed account as pending, to wait for the bank's transaction", async () => {
    const { user } = register(accountOut({ connection_id: "conn-9", feed_provider: "simplefin" }));
    const form = await fill(user, { payee: "Book Shop", category: "Groceries", amount: "55.00" });
    expect(form).toHaveTextContent(/counts from its date/);
    await user.click(within(form).getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(apiMock.POST).toHaveBeenCalledWith("/transactions", {
        body: {
          account: "assets.checking",
          category: "expenses.groceries",
          amount: "-55.00",
          date: "2026-11-17",
          status: "pending",
          payee: "Book Shop",
        },
      }),
    );
    expect(await screen.findByRole("status")).toHaveTextContent(/counts from its date/);
    expect(screen.queryByRole("form", { name: "Add transaction" })).not.toBeInTheDocument();
  });

  // feed_provider alone says whether an account has a feed (#1665).
  it.each([
    ["waits for both banks where both accounts have a feed", "simplefin", "expected"],
    ["posts at once where neither has one", null, "posted"],
  ])("with no connection_id, a transfer %s", async (_what, feed_provider, status) => {
    const here = accountOut({ connection_id: null, feed_provider });
    const there = accountOut({ id: "a-9", name: "Reserve", path: "assets.reserve", type: "savings", connection_id: null, feed_provider });
    const { user } = register(here, [], undefined, { "GET /accounts": ok([here, there]) });
    const form = await fill(user, { category: "Transfer to Reserve", amount: "40.00" });
    await user.click(within(form).getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(apiMock.POST).toHaveBeenCalledWith("/transactions/transfer", {
        body: { from_account: "assets.checking", to_account: "assets.reserve", amount: "40.00", date: "2026-11-17", status },
      }),
    );
  });

  it.each([
    ["counts now and is matched later on an account with a feed", "simplefin", /counts from its date/, 1],
    ["is just saved on one without", null, /^Saved\.$/, 0],
  ])("with no connection_id, a manual transaction %s", async (_what, feed_provider, said, mergeReads) => {
    const { user } = register(accountOut({ connection_id: null, feed_provider }));
    const form = await fill(user, { payee: "Book Shop", category: "Groceries", amount: "55.00" });
    await user.click(within(form).getByRole("button", { name: "Save" }));
    expect(await screen.findByRole("status")).toHaveTextContent(said);
    // So are the split entries waiting on an account with a feed.
    const reads = apiMock.GET.mock.calls.filter(([path]) => path === "/merges").length;
    expect(reads > 0).toBe(mergeReads > 0);
  });

  // Its register follows the balance the feed reports: no bank row will come (#1660).
  it.each(["loan", "property"] as const)("says nothing of a match once a manual transaction on a %s with a feed is saved", async (type) => {
    const { user } = register(accountOut({ connection_id: null, feed_provider: "simplefin", type }), [], undefined, {
      "GET /accounts/{account_id}/loan-terms": ok(null),
      "GET /accounts/{account_id}/equity": ok({ has_linked_loans: false, loans: [] }),
    });
    const form = await fill(user, { payee: "Example Lender", category: "Groceries", amount: "55.00" });
    expect(form).not.toHaveTextContent(/bank’s transaction/);
    await user.click(within(form).getByRole("button", { name: "Save" }));
    expect(await screen.findByRole("status")).toHaveTextContent(/^Saved\.$/);
  });

  describe("a payee taken from the list (#1591, decision 435)", () => {
    const listed = (payee: string, category: string | null) =>
      ({ payee, count: 4, last_used: "2026-11-02", category });
    const PAYEES = { "GET /payees": ok({ items: [listed("Book Shop", "expenses.groceries"), listed("Book Fair", null)] }) };
    async function openForm() {
      const { user } = register(accountOut({ connection_id: "conn-9", feed_provider: "simplefin" }), [], undefined, PAYEES);
      await user.click(await screen.findByRole("button", { name: "Add transaction" }));
      const form = within(screen.getByRole("form", { name: "Add transaction" }));
      await form.findByRole("option", { name: "Groceries" });
      const payee = form.getByLabelText("Payee (optional)");
      const take = async (name: string) => {
        await user.clear(payee);
        await user.type(payee, "book");
        await user.click(await screen.findByRole("option", { name }));
      };
      return { user, form, payee, take, category: form.getByLabelText("Category or account") };
    }

    it("fills the category it was last given, which saves with it", async () => {
      const { user, form, take, category } = await openForm();
      await take("Book Shop");
      expect(category).toHaveValue("expenses.groceries");
      await user.type(form.getByLabelText("Amount"), "12.00");
      await user.click(form.getByRole("button", { name: "Save" }));
      await waitFor(() =>
        expect(apiMock.POST).toHaveBeenCalledWith("/transactions", {
          body: expect.objectContaining({ payee: "Book Shop", category: "expenses.groceries" }),
        }),
      );
    });

    it("never replaces a category the person chose", async () => {
      const { user, take, category } = await openForm();
      await user.selectOptions(category, "Transfer to Wallet");
      await take("Book Shop");
      expect(category).toHaveValue("[assets.wallet]");
    });

    it("takes the filled category back once the field names another payee", async () => {
      const { user, take, payee, category } = await openForm();
      await take("Book Shop");
      await take("Book Fair");
      expect(category).toHaveValue("");
      await take("Book Shop");
      await user.type(payee, " annex");
      expect(category).toHaveValue("");
    });
  });

  it("adds a transaction with a tag made as it is typed (#1728)", async () => {
    const { user } = register(accountOut({ connection_id: "conn-9", feed_provider: "simplefin" }), [], undefined, {
      "POST /tags": ok(tagOut("Maine 2026")),
    });
    await user.click(await screen.findByRole("button", { name: "Add transaction" }));
    const form = within(screen.getByRole("form", { name: "Add transaction" }));
    await form.findByRole("option", { name: "Groceries" });
    await user.selectOptions(form.getByLabelText("Category or account"), "Groceries");
    await user.type(form.getByLabelText("Amount"), "12.00");
    await user.type(form.getByLabelText("Tags (optional)"), "Maine 2026");
    await screen.findByRole("option", { name: "Create “Maine 2026”" });
    await user.keyboard("{Enter}");
    await form.findByRole("button", { name: "Remove Maine 2026" });
    await user.click(form.getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(apiMock.POST).toHaveBeenCalledWith("/transactions", {
        body: expect.objectContaining({ tags: ["id-maine-2026"] }),
      }),
    );
  });

  it("reads a save's transfer candidates as the register's list entries (#1229)", () => {
    const [entry] = savedCandidates(
      {
        ...handEntry,
        id: "tx-wallet",
        amount: "-50.00",
        date: "2026-11-17",
        description: "to checking",
        transfer_candidates: [
          {
            outgoing_id: "tx-wallet",
            incoming_id: "tx-bank",
            transaction_id: "tx-bank",
            account_path: "assets.checking",
            account_name: "Everyday",
            date: "2026-11-18",
            days_apart: 1,
          },
        ],
      },
      CASH,
    );
    expect(entry).toEqual({
      outgoing_id: "tx-wallet",
      incoming_id: "tx-bank",
      amount: "50.00",
      date_gap_days: 1,
      outgoing_description: "to checking",
      incoming_description: null,
      outgoing_account_name: "Wallet",
      incoming_account_name: "Everyday",
      outgoing_date: "2026-11-17",
      incoming_date: "2026-11-18",
      suggestion_id: null,
    });
  });

  it("shows a saved row's transfer candidate on the row, with Link (#1229)", async () => {
    const saved = {
      ...handEntry,
      id: "tx-wallet",
      payee: "Cash",
      status: "pending",
      amount: "50.00",
      date: "2026-11-17",
      transfer_candidates: [
        {
          outgoing_id: "tx-bank",
          incoming_id: "tx-wallet",
          transaction_id: "tx-bank",
          account_path: "assets.checking",
          account_name: "Everyday",
          date: "2026-11-16",
          days_apart: 1,
        },
      ],
    };
    let posted = false;
    const { user } = register(CASH, [], undefined, {
      "POST /transactions": () => {
        posted = true;
        return ok(saved, 201);
      },
      "GET /transactions": () =>
        ok({ items: posted ? [saved] : [], total: posted ? 1 : 0, limit: 50, offset: 0 }),
      // The server's list names the pair too once the row exists.
      "GET /matching/transfer-candidates": () => ok(posted ? savedCandidates(saved, CASH) : []),
      "POST /matching/confirm-transfer": ok({ merged_transaction_id: "tx-merged" }),
      "POST /matching/link-preview": ok(linkPreview()),
    });
    const form = await fill(user, { payee: "Cash", category: "Groceries", amount: "50.00", direction: "Money in" });
    await user.click(within(form).getByRole("button", { name: "Save" }));

    expect(await screen.findByText("Recommended transfer")).toHaveTextContent(
      "Recommended transfer. A transfer from Everyday, its date Nov 16, 2026",
    );
    // The link panel with its rule's options (#1228, decision 241).
    await user.click(screen.getByRole("button", { name: "Link transfer…" }));
    await screen.findByRole("checkbox", { name: /Link these automatically from now on/ });
    await user.click(screen.getByRole("button", { name: "Link transfer" }));
    await waitFor(() =>
      expect(apiMock.POST).toHaveBeenCalledWith("/matching/confirm-transfer", {
        body: {
          outgoing_id: "tx-bank",
          incoming_id: "tx-wallet",
          create_rule: false,
          link_earlier: false,
          confirm_links: null,
        },
      }),
    );
  });

  it("books a due entry on an account with no feed", async () => {
    const { user } = register(accountOut({ id: "a-3", name: "Wallet", path: "assets.wallet", type: "cash" }));
    const form = await fill(user, { payee: "Refund", category: "Groceries", amount: "12.5", direction: "Money in" });
    expect(form).toHaveTextContent(/counts from its date/);
    await user.click(within(form).getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(apiMock.POST).toHaveBeenCalledWith("/transactions", {
        body: {
          account: "assets.wallet",
          category: "expenses.groceries",
          amount: "12.5",
          date: "2026-11-17",
          status: "pending",
          payee: "Refund",
        },
      }),
    );
  });

  it("makes a transfer between two fed accounts through the transfer route, waiting for the banks", async () => {
    const { user } = register(accountOut({ connection_id: "conn-9", feed_provider: "simplefin" }));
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
    expect(form).toHaveTextContent(/Neither account's bank sends a transaction for this transfer/);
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

  it("saves a transfer with a bank feed on one side only as pending, counting on both accounts now", async () => {
    // Money in to the wallet (no feed) from Savings (fed).
    const { user } = register(accountOut({ id: "a-3", name: "Wallet", path: "assets.wallet", type: "cash" }));
    const form = await fill(user, {
      payee: "",
      category: "Transfer from Savings",
      amount: "200.00",
      direction: "Money in",
    });
    expect(form).toHaveTextContent(
      "Only Savings's bank sends a transaction for this transfer, so it counts on both accounts now; Savings's bank transaction joins it when it arrives.",
    );
    await user.click(within(form).getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(apiMock.POST).toHaveBeenCalledWith("/transactions/transfer", {
        body: {
          from_account: "assets.savings",
          to_account: "assets.wallet",
          amount: "200.00",
          date: "2026-11-17",
          status: "pending",
        },
      }),
    );
    // It does not wait out of the balance, so the register does not say it does.
    expect(await screen.findByRole("status")).toHaveTextContent(/^Saved\.$/);
  });

  it("names the fed account from this account's side too", async () => {
    // Money out of a fed checking account to the wallet (no feed).
    const { user } = register(accountOut({ connection_id: "conn-9", feed_provider: "simplefin" }));
    const form = await fill(user, { payee: "ATM", category: "Transfer to Wallet", amount: "60.00" });
    expect(form).toHaveTextContent(
      "Only Checking's bank sends a transaction for this transfer, so it counts on both accounts now; Checking's bank transaction joins it when it arrives.",
    );
    await user.click(within(form).getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(apiMock.POST).toHaveBeenCalledWith("/transactions/transfer", {
        body: expect.objectContaining({ from_account: "assets.checking", to_account: "assets.wallet", status: "pending" }),
      }),
    );
  });

  it("saves a transfer from a fed account to a fed loan as pending: the loan's bank sends no row for it", async () => {
    // A loan follows the balance its feed reports (decision 406), so only
    // the paying account's bank row comes for the transfer.
    const { user } = register(accountOut({ connection_id: "conn-9", feed_provider: "simplefin" }));
    const form = await fill(user, { payee: "", category: "Transfer to Car Loan", amount: "482.04" });
    expect(form).toHaveTextContent(
      "Only Checking's bank sends a transaction for this transfer, so it counts on both accounts now; Checking's bank transaction joins it when it arrives.",
    );
    await user.click(within(form).getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(apiMock.POST).toHaveBeenCalledWith("/transactions/transfer", {
        body: expect.objectContaining({ from_account: "assets.checking", to_account: "liabilities.car_loan", status: "pending" }),
      }),
    );
  });

  it("never requires the payee: an entry that waits for the bank saves without one", async () => {
    const { user } = register(accountOut({ connection_id: "conn-9", feed_provider: "simplefin" }));
    const form = await fill(user, { payee: "", category: "Groceries", amount: "55.00" });
    expect(within(form).getByLabelText("Payee (optional)")).not.toBeRequired();
    // What settles it is the amount inside the match window, not the payee.
    expect(form).toHaveTextContent(
      "The manual transaction counts from its date.",
    );
    expect(form).not.toHaveTextContent(/by its payee/);
    await user.click(within(form).getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(apiMock.POST).toHaveBeenCalledWith("/transactions", {
        body: {
          account: "assets.checking",
          category: "expenses.groceries",
          amount: "-55.00",
          date: "2026-11-17",
          status: "pending",
        },
      }),
    );
  });

  it("refreshes every cached read once saved, as a row action does", async () => {
    const view = register(accountOut({ connection_id: "conn-9", feed_provider: "simplefin" }));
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

  it("confirms a planned entry was saved", async () => {
    const { user } = register(accountOut({ connection_id: "conn-9", feed_provider: "simplefin" }));
    const form = await fill(user, { payee: "Book Shop", category: "Groceries", amount: "55.00" });
    await user.clear(within(form).getByLabelText("Date"));
    await user.type(within(form).getByLabelText("Date"), "2026-12-20");
    await user.click(within(form).getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(apiMock.POST).toHaveBeenCalledWith("/transactions", {
        body: expect.objectContaining({ date: "2026-12-20", status: "expected" }),
      }),
    );
    expect(await screen.findByText("Saved.")).toBeInTheDocument();
  });

  it("lists hand entries in All activity", async () => {
    register(accountOut({ connection_id: "conn-9", feed_provider: "simplefin" }), [handEntry]);
    expect(await screen.findByText("Book Shop")).toBeInTheDocument();
    expect(pageQueries()[0]).toMatchObject({ register_view: "activity", register_section: "history" });
  });
});

describe("Account register: the three views (#1186, decision 229)", () => {
  const CASH = accountOut({ id: "a-3", name: "Wallet", path: "assets.wallet", type: "cash" });
  const FED = accountOut({ connection_id: "conn-9", feed_provider: "simplefin" });
  const row = (over: Partial<TransactionOut> = {}): TransactionOut =>
    instanceRow({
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
      ...over,
    });

  function register(
    account: ReturnType<typeof accountOut>,
    rows: TransactionOut[] = [],
    route?: string,
    over: Parameters<typeof mockApi>[0] = {},
  ) {
    mockApi({
      "GET /categories": ok([]),
      "GET /accounts": ok([account]),
      "GET /accounts/{account_id}": ok(account),
      "GET /accounts/{account_id}/charts/balance": balanceChartRoute,
      "GET /connections": ok([]),
      "GET /transactions": ok({ items: rows, total: rows.length, limit: 50, offset: 0 }),
      "GET /matching/transfer-candidates": ok([]),
      "GET /matching/proposed": ok([]),
      "GET /merges": ok([]),
      ...over,
    });
    return renderWithProviders(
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
      { route: route ?? `/accounts/${account.id}` },
    );
  }
  const tab = (name: string) => screen.getByRole("tab", { name });
  const selected = () =>
    within(screen.getByRole("tablist", { name: "View" }))
      .getAllByRole("tab")
      .filter((t) => t.getAttribute("aria-selected") === "true")
      .map((t) => t.textContent);
  const lastStatus = () => pageQueries().at(-1)?.status;

  it("opens on All activity, and sends each view's own status", async () => {
    const { user } = register(FED);
    await screen.findByText("No transactions match.");
    expect(selected()).toEqual(["All activity"]);
    expect(lastStatus()).toBeUndefined();
    expect(screen.queryByLabelText("Transaction status")).not.toBeInTheDocument();

    await user.click(tab("Not cleared"));
    await waitFor(() => expect(lastStatus()).toEqual(["unmatched"]));
    expect(selected()).toEqual(["Not cleared"]);
    // An empty Not cleared view says nothing is waiting.
    expect(await screen.findByText("Nothing is waiting for the bank on this account.")).toBeInTheDocument();
    expect(screen.getByTestId("search")).toHaveTextContent("?status=unmatched");

    await user.click(tab("Upcoming"));
    await waitFor(() => expect(lastStatus()).toEqual(["upcoming"]));
    expect(screen.getByTestId("search")).toHaveTextContent("?status=upcoming");

    await user.click(tab("All activity"));
    await waitFor(() => expect(lastStatus()).toBeUndefined());
    // All activity is the address with no status.
    expect(screen.getByTestId("search")).toBeEmptyDOMElement();
  });

  describe("on an account with no bank feed (#1665)", () => {
    const wallet = (notCleared: number, over: Parameters<typeof accountOut>[0] & { today_balance?: string } = {}) => ({
      ...accountOut({ type: "cash" }),
      bank_snapshot: {
        kind: "latest" as const, status: "not_connected", freshness: "unknown", time_precision: "unknown",
        available_balance_status: "missing", comparison: null,
        register_balance: {
          ledger_cutoff: "today", purser_balance: "-5.0000", cleared_balance: "0.0000",
          pending_at_bank_count: 0, pending_at_bank_total: "0.0000",
          uncleared_count: notCleared, uncleared_total: "-5.0000",
          not_cleared_count: notCleared, not_cleared_total: "-5.0000",
        },
      },
      ...over,
    });
    const entry = row({ status: "pending", clearing_status: "not_cleared", clearing_date: "2026-11-12", clearing_marked: false });

    it("has the ring, the Not cleared count and its own words, and no balance band", async () => {
      const { user } = register(wallet(1), [entry]);
      expect(await screen.findByRole("button", { name: "Not cleared: in Purser since Nov 12. Mark it cleared" })).toBeInTheDocument();
      expect(screen.getByRole("columnheader", { name: "Cleared" })).toBeInTheDocument();
      expect(screen.queryByRole("region", { name: "Balance summary" })).toBeNull();
      const notCleared = screen.getByRole("tab", { name: /^Not cleared/ });
      expect(notCleared).toHaveTextContent("Not cleared 1");
      await user.click(notCleared);
      expect(await screen.findByText("In Purser and not marked cleared yet.")).toBeInTheDocument();
      expect(screen.queryByText(/online sync|online balance|waiting/i)).toBeNull();
    });

    it("says when everything is cleared", async () => {
      register(wallet(0), [], "/accounts/a-1?status=unmatched");
      expect(await screen.findByText("Everything on this account is cleared.")).toBeInTheDocument();
      expect(screen.queryByText("In Purser and not marked cleared yet.")).toBeNull();
    });

    it("keeps a card's credit remaining, without a comparison", async () => {
      register(wallet(1, { type: "credit_card", credit_limit: "100.0000", today_balance: "-5.0000" }), [entry]);
      const band = await screen.findByRole("region", { name: "Balance summary" });
      expect(band).toHaveTextContent("Credit remaining $95.00 of $100");
      expect(band).not.toHaveTextContent(/bank|cleared/i);
    });
  });

  it.each([
    ["checking", "/accounts/a-1?status=pending"],
    ["brokerage", "/accounts/a-1?tab=positions&status=unmatched"],
  ])("keeps the %s balance shortcut on Not cleared and names the feed once", async (type, route) => {
    const fetchedAt = new Date(Date.now() - 2 * 3_600_000).toISOString();
    const account = {
      ...FED,
      type,
      ...(type === "brokerage" ? { holdings_source: "manual" as const, feed_balance_is_cash: true } : {}),
      bank_snapshot: {
        status: "ok",
        kind: "latest",
        available_balance_status: "reported",
        time_precision: "date",
        source: "simplefin",
        fetched_at: fetchedAt,
        balance: "205.00",
        balance_date: "2026-11-10",
        freshness: "fresh",
        comparison: {
          ledger_cutoff: "today",
          purser_balance: "150.00",
          cleared_balance: "205.00",
          posted_balance: "205.00",
          pending_inclusive_balance: "150.00",
          ledger_balance: "150.00",
          basis: "pending_inclusive",
          basis_learned: "pending_inclusive",
          basis_pinned: false,
          matches_either_basis: false,
          difference: "-55.00",
          unexplained_difference: "0",
          not_cleared_count: 1,
          not_cleared_total: "-55.00",
          uncleared_count: 1,
          uncleared_total: "-55.00",
          pending_at_bank_count: 0,
          pending_at_bank_total: "0",
        },
      } satisfies components["schemas"]["BankSnapshot"],
    };
    const { user } = register(account, [row({ unmatched: "hand_entry" })], route, {
      "GET /connections": ok([connectionOut({ id: "conn-9", last_fetch_at: fetchedAt })]),
      "GET /accounts/{account_id}/holdings/summary": ok(holdingsSummaryOut()),
      "GET /holdings/portfolio": ok(portfolioOut()),
      "GET /accounts/{account_id}/positions": ok([]),
    });
    const shortcut = await screen.findByRole("link", { name: "1 not cleared · -$55.00" });
    if (type === "brokerage") {
      expect(screen.getByRole("tab", { name: "Holdings" })).toHaveAttribute("aria-selected", "true");
      expect(screen.getByRole("button", { name: "Back to holdings" })).toBeVisible();
      expect(shortcut).not.toHaveAttribute("aria-current");
    }
    expect(shortcut).toHaveAttribute("href", "/accounts/a-1?status=unmatched");
    expect(await screen.findByText("· 2 hours ago", { exact: false })).toBeVisible();
    expect(screen.getAllByText(/SimpleFIN/)).toHaveLength(1);
    expect(screen.getAllByText(/2 hours ago/)).toHaveLength(1);

    await user.click(shortcut);
    await waitFor(() => expect(lastStatus()).toEqual(["unmatched"]));
    const notCleared = screen.getByRole("tab", { name: /Not cleared/ });
    expect(notCleared).toHaveAttribute("aria-selected", "true");
    expect(shortcut).toHaveAttribute("href", "/accounts/a-1?status=unmatched");
    expect(shortcut).toHaveAttribute("aria-current", "true");
    await user.click(shortcut);
    expect(notCleared).toHaveAttribute("aria-selected", "true");
    expect(screen.getByTestId("search")).toHaveTextContent("?status=unmatched");
    expect(lastStatus()).toEqual(["unmatched"]);

    await user.click(tab("All activity"));
    await waitFor(() => expect(lastStatus()).toBeUndefined());
    expect(selected()).toEqual(["All activity"]);
  });

  it("narrows All activity to pending or posted with its secondary filter", async () => {
    const { user } = register(FED);
    const filter = await screen.findByRole("group", { name: "Status" });
    expect(within(filter).getByRole("button", { name: "All" })).toHaveAttribute("aria-pressed", "true");

    await user.click(within(filter).getByRole("button", { name: "Pending" }));
    await waitFor(() => expect(lastStatus()).toEqual(["pending"]));
    expect(screen.getByTestId("search")).toHaveTextContent("?status=pending");
    expect(selected()).toEqual(["All activity"]);

    await user.click(within(filter).getByRole("button", { name: "Posted" }));
    await waitFor(() => expect(lastStatus()).toEqual(["posted"]));
    await user.click(within(filter).getByRole("button", { name: "All" }));
    await waitFor(() => expect(lastStatus()).toBeUndefined());

    // The other views have no secondary filter.
    await user.click(tab("Upcoming"));
    expect(screen.queryByRole("group", { name: "Status" })).not.toBeInTheDocument();
  });

  it.each([
    ["expected", "Upcoming", ["upcoming"], null],
    ["upcoming", "Upcoming", ["upcoming"], null],
    ["hand_entered", "Not cleared", ["unmatched"], null],
    ["unmatched", "Not cleared", ["unmatched"], null],
    ["pending", "All activity", ["pending"], "Pending"],
    ["posted", "All activity", ["posted"], "Posted"],
  ])("opens ?status=%s on %s", async (param, view, status, pressed) => {
    register(FED, [], `/accounts/a-1?status=${param}`);
    await waitFor(() => expect(lastStatus()).toEqual(status));
    expect(selected()).toEqual([view]);
    if (pressed)
      expect(
        within(screen.getByRole("group", { name: "Status" })).getByRole("button", { name: pressed }),
      ).toHaveAttribute("aria-pressed", "true");
  });

  it("lands a late bill's link on its row: the day, the view and the row scrolled to", async () => {
    // jsdom has no scrollIntoView: the page calls it when it exists.
    const scrolled: Element[] = [];
    Element.prototype.scrollIntoView = function () {
      scrolled.push(this);
    };
    try {
      const late = row({ id: "tx-late", schedule_id: "s-1", origin: "rule", payee: "Example Water Co", date: "2026-11-10" });
      // The link Needs attention made before the views, and the one it makes now.
      for (const status of ["expected", "upcoming"]) {
        const view = register(
          FED,
          [late],
          `/accounts/a-1?status=${status}&start=2026-11-10&end=2026-11-10&transaction=tx-late`,
        );
        await screen.findByText("Example Water Co");
        expect(pageQueries().at(-1)).toMatchObject({ status: ["upcoming"], start: "2026-11-10", end: "2026-11-10" });
        expect(screen.getByLabelText("Start date")).toHaveValue("2026-11-10");
        await waitFor(() => expect(scrolled).toContain(document.getElementById("transaction-tx-late")));
        view.unmount();
      }
    } finally {
      delete (Element.prototype as { scrollIntoView?: unknown }).scrollIntoView;
    }
  });

  it("opens the entry's own edit form from an Edit entry link (&edit=1), and only where a row has one (#1188)", async () => {
    const entry = row({ id: "tx-entry", unmatched: "hand_entry" });
    const planned = row({ id: "tx-plan", schedule_id: "s-1", origin: "rule", payee: "Example Water Co" });
    // An unmatched entry's "Edit entry" link.
    const view = register(
      FED,
      [entry, row({ id: "tx-other", payee: "Corner Cafe", unmatched: "hand_entry" })],
      "/accounts/a-1?status=unmatched&start=2026-11-10&end=2026-11-10&transaction=tx-entry&edit=1",
    );
    const form = await screen.findByRole("form", { name: "Edit this entry" });
    // The linked row's form, not every hand entry's.
    expect(screen.getAllByRole("form", { name: "Edit this entry" })).toHaveLength(1);
    expect(within(form).getByDisplayValue("Book Shop")).toBeInTheDocument();
    view.unmount();

    // Without the parameter the row is only scrolled to.
    const plain = register(FED, [entry], "/accounts/a-1?status=unmatched&transaction=tx-entry");
    await screen.findByText("Book Shop");
    expect(screen.queryByRole("form", { name: "Edit this entry" })).not.toBeInTheDocument();
    plain.unmount();

    // A schedule's occurrence has no such form: the parameter opens nothing.
    register(FED, [planned], "/accounts/a-1?status=upcoming&transaction=tx-plan&edit=1");
    await screen.findByText("Example Water Co");
    expect(screen.queryByRole("form", { name: "Edit this entry" })).not.toBeInTheDocument();
  });

  it("says why each row of Not cleared is waiting", async () => {
    const rows = [
      row({ unmatched: "hand_entry" }),
      row({
        id: "tx-atm",
        payee: null,
        description: "Cash withdrawal",
        status: "pending",
        is_transfer: true,
        transfer_account_path: "assets.wallet",
        category_path: null,
        unmatched: "transfer_side",
        transfer_editable: true,
      }),
      row({
        id: "tx-split",
        payee: "EXAMPLE PAYROLL",
        status: "posted",
        origin: "import",
        amount: "400.0000",
        split_lines: 3,
        split_account_path: "assets.payroll",
        split_entry: "waiting",
        unmatched: "split_entry",
      }),
    ];
    const { user } = register(FED, rows, "/accounts/a-1?status=unmatched");
    // A hand entry keeps its badge and its actions.
    expect(await screen.findByText("Book Shop")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "More actions for Book Shop" }));
    expect((await screen.findAllByRole("menuitem")).map((i) => i.textContent)).toEqual(["Edit", "Mark paid", "Delete"]);
    await user.keyboard("{Escape}");

    // A pending transfer whose side here the bank has not shown: a Hint says the row joins it.
    const transfer = document.getElementById("transaction-tx-atm")!;
    expect(within(transfer).getByText("Transfer to Wallet", { selector: "span" })).toBeInTheDocument();
    expect(within(transfer).queryByText("waiting for its bank transaction")).not.toBeInTheDocument();
    // A waiting split entry has a badge for its own state.
    const split = document.getElementById("transaction-tx-split")!;
    expect(within(split).getByText("waiting for its bank transaction")).toHaveTextContent(/matches it to the entry/);
  });

  it("keeps each row's actions in Upcoming", async () => {
    const occurrence = row({ id: "tx-occ", payee: "Example Water Co", schedule_id: "s-1", origin: "rule" });
    const ahead = row({ id: "tx-ahead", payee: "Book Shop", date: "2026-12-20" });
    const uncleared = row({ id: "tx-file", payee: "Example Check", origin: "import" });
    const { user } = register(FED, [occurrence, ahead, uncleared], "/accounts/a-1?status=upcoming");
    const menu = async (name: string) => {
      await user.click(await screen.findByRole("button", { name: `More actions for ${name}` }));
      const items = (await screen.findAllByRole("menuitem")).map((i) => i.textContent);
      await user.keyboard("{Escape}");
      return items;
    };
    expect(await menu("Example Water Co")).toEqual(["Enter", "Override", "Mark paid", "Skip"]);
    expect(await menu("Book Shop")).toEqual(["Edit", "Mark paid", "Delete"]);
    expect(await menu("Example Check")).toEqual(["Mark paid", "Delete"]);
  });

  describe.each(["loan", "property"] as const)("on a %s with a feed (#1660)", (type) => {
    const lender = { ...CASH, type, feed_provider: "simplefin" as const };
    const open = (over: Partial<Parameters<typeof row>[0]>, routes = {}) =>
      register(lender, [row({ id: "tx-occ", payee: "Example Lender", account_path: CASH.path, ...over })], "/accounts/a-3?status=upcoming", {
        "GET /accounts": ok([lender]),
        "GET /accounts/{account_id}/loan-terms": ok(null),
        "GET /accounts/{account_id}/equity": ok({ has_linked_loans: false, loans: [] }),
        ...routes,
      });
    const menu = async (user: ReturnType<typeof open>["user"]) => {
      await user.click(await screen.findByRole("button", { name: "More actions for Example Lender" }));
      return screen.getAllByRole("menuitem").map((item) => item.textContent);
    };

    it("Mark paid enters a planned bill as pending", async () => {
      const { user } = open({ schedule_id: "s-1", origin: "rule" }, { "POST /expected/{transaction_id}/settle": ok({}) });
      expect(await menu(user)).toEqual(["Enter", "Override", "Mark paid", "Find payment", "Skip"]);
      await user.click(screen.getByRole("menuitem", { name: "Mark paid" }));
      const confirm = await screen.findByRole("group", { name: "Mark Example Lender paid" });
      expect(confirm).toHaveTextContent(
        "Paid enters this as pending, -$55.00 on Nov 5, 2026, and it counts in the balance. It stays pending, so the lender's or bank's own transaction can still match it if one comes.",
      );
      await user.click(within(confirm).getByRole("button", { name: "Paid" }));
      await waitFor(() =>
        expect(apiMock.POST).toHaveBeenCalledWith("/expected/{transaction_id}/settle", {
          params: { path: { transaction_id: "tx-occ" } },
          body: {},
        }),
      );
      expect(apiMock.POST).not.toHaveBeenCalledWith("/transactions/{tx_id}/post", expect.anything());
    });

    it("Find payment matches the lender's row to the bill", async () => {
      const { user } = open({ schedule_id: "s-1", origin: "rule" }, { "POST /matching/match": ok({}) });
      await menu(user);
      await user.click(screen.getByRole("menuitem", { name: "Find payment" }));
      expect(await screen.findByText(/Which bank transaction paid this/)).toBeInTheDocument();
    });

    it.each([
      ["a manual transaction", { status: "pending", origin: "human" }, ["Edit", "Split…", "Void…", "Find payment"]],
      ["a split", { status: "pending", origin: "human", split_lines: 2, category_path: null, split_account_path: CASH.path }, ["Edit", "Find payment"]],
      ["an entered bill", { status: "pending", origin: "rule", schedule_id: "s-1" }, ["Edit", "Split…", "Void…", "Find payment"]],
    ] as const)("offers no Post on %s", async (_what, over, actions) => {
      const { user } = open(over);
      expect(await menu(user)).toEqual(actions);
    });
  });

  it("marks an expected row paid on an account with no bank feed by posting it as entered", async () => {
    const occurrence = row({ id: "tx-occ", payee: "Example Allowance", schedule_id: "s-1", origin: "rule", account_path: "assets.wallet" });
    const { user } = register(CASH, [occurrence], "/accounts/a-3?status=upcoming", {
      "POST /transactions/{tx_id}/post": ok({}),
    });
    await screen.findByText("Example Allowance");
    await chooseRowAction(user, "Example Allowance", "Mark paid");
    const confirm = await screen.findByRole("group", { name: "Mark Example Allowance paid" });
    // No bank row to pick: it says what Paid does.
    expect(confirm).toHaveTextContent(
      "This account has no bank feed, so there is no bank transaction to match. Paid posts this as entered, -$55.00 on Nov 5, 2026, and it counts in the balance now.",
    );
    expect(screen.queryByText(/Which bank transaction paid this/)).not.toBeInTheDocument();
    const before = pageQueries().length;
    await user.click(within(confirm).getByRole("button", { name: "Paid" }));
    await waitFor(() =>
      expect(apiMock.POST).toHaveBeenCalledWith("/transactions/{tx_id}/post", { params: { path: { tx_id: "tx-occ" } } }),
    );
    expect(apiMock.POST).not.toHaveBeenCalledWith("/matching/match", expect.anything());
    // The register reads again, and the confirmation closes.
    await waitFor(() => expect(pageQueries().length).toBeGreaterThan(before));
    expect(screen.queryByRole("group", { name: "Mark Example Allowance paid" })).not.toBeInTheDocument();
  });

  it("finds the bank transaction of a transfer whose other account has a feed, and never posts it (#1609)", async () => {
    const savings = accountOut({ id: "a-2", name: "Savings", path: "assets.savings", type: "savings", connection_id: "conn-1", feed_provider: "simplefin" });
    const transfer = row({
      id: "tx-move", payee: null, schedule_id: "s-1", origin: "rule", account_path: "assets.wallet",
      is_transfer: true, transfer_account_path: savings.path, category_path: null,
    });
    const { user } = register(CASH, [transfer], "/accounts/a-3?status=upcoming", {
      "GET /accounts": ok([CASH, savings]),
      "GET /expected/{transaction_id}/candidates": ok({
        transaction_id: "tx-move", days: 10, automatic_days: 10, wider_days: 30, truncated: false,
        rows: [{
          transaction_id: "tx-bank", account_id: savings.id, account_name: savings.name, date: "2026-11-05",
          amount: "55.0000", payee: "Example Deposit", description: null, status: "posted",
          days_apart: 0, amount_difference: "0.0000", in_automatic_window: true,
        }],
      }),
      "POST /expected/{transaction_id}/link": ok({}),
    });
    await screen.findByText(`Transfer to ${savings.name}`, { selector: "span" });
    await user.click(screen.getByRole("button", { name: /^More actions for/ }));
    await user.click(await screen.findByRole("menuitem", { name: "Mark paid" }));
    await user.click(await screen.findByRole("button", { name: /Example Deposit/ }));
    await waitFor(() =>
      expect(apiMock.POST).toHaveBeenCalledWith("/expected/{transaction_id}/link", {
        params: { path: { transaction_id: "tx-move" } },
        body: { posted_id: "tx-bank" },
      }),
    );
  });

  it("still asks which bank transaction paid on an account with a feed", async () => {
    const occurrence = row({ id: "tx-occ", payee: "Example Water Co", schedule_id: "s-1", origin: "rule" });
    const { user } = register(FED, [occurrence], "/accounts/a-1?status=upcoming");
    await screen.findByText("Example Water Co");
    await chooseRowAction(user, "Example Water Co", "Mark paid");
    expect(await screen.findByText(/Which bank transaction paid this/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Paid" })).not.toBeInTheDocument();
  });

  it("lists the entries no bank transaction fits under Account reconciliation, in Not cleared only, with Keep", async () => {
    const group = splitEntriesOut({
      account_id: "a-1",
      account: "assets.checking",
      account_name: "Checking",
      reconcile_count: 1,
      entries: [
        { transaction_id: "tx-old", line: 2, date: "2026-08-14", payee: "EXAMPLE PAYROLL", memo: null, amount: "400.0000", waiting_days: 95, no_counterpart: true },
        { transaction_id: "tx-new", line: 1, date: "2026-11-14", payee: "EXAMPLE BONUS", memo: null, amount: "200.0000", waiting_days: 3, no_counterpart: false },
      ],
    });
    const { user } = register(FED, [], undefined, {
      "GET /merges": ok([group]),
      "POST /merges/keep": ok(mergeOut({ dry_run: false })),
    });
    await screen.findByText("No transactions match.");
    expect(screen.queryByRole("region", { name: "Account reconciliation" })).not.toBeInTheDocument();

    await user.click(tab("Not cleared"));
    const block = await screen.findByRole("region", { name: "Account reconciliation" });
    expect(block).toHaveTextContent(
      "These are older split entries no bank transaction fits. Keep leaves an entry as recorded and stops waiting for one; Undo Keep in the split editor takes a Keep back.",
    );
    // Only the entry the server flags, with its date, name and amount.
    const lines = within(block).getAllByRole("listitem");
    expect(lines).toHaveLength(1);
    expect(lines[0]).toHaveTextContent("Aug 14, 2026EXAMPLE PAYROLL$400.00");
    expect(within(block).queryByText("EXAMPLE BONUS")).not.toBeInTheDocument();

    const before = apiMock.GET.mock.calls.filter(([path]) => path === "/merges").length;
    await user.click(within(block).getByRole("button", { name: "Keep EXAMPLE PAYROLL, Aug 14, 2026" }));
    await waitFor(() =>
      expect(apiMock.POST).toHaveBeenCalledWith("/merges/keep", {
        body: { entries: [{ transaction_id: "tx-old", line: 2 }], dry_run: false },
      }),
    );
    expect(await within(block).findByRole("status")).toHaveTextContent("Kept EXAMPLE PAYROLL, Aug 14, 2026: it stays as recorded.");
    // The waiting entries are read again.
    await waitFor(() =>
      expect(apiMock.GET.mock.calls.filter(([path]) => path === "/merges").length).toBeGreaterThan(before),
    );
  });

  it("shows no reconciliation block on an account with nothing to reconcile", async () => {
    register(FED, [], "/accounts/a-1?status=unmatched", { "GET /merges": ok([splitEntriesOut({ account_id: "a-1" })]) });
    await screen.findByText("Nothing is waiting for the bank on this account.");
    expect(screen.queryByRole("region", { name: "Account reconciliation" })).not.toBeInTheDocument();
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
          <RegisterRow t={t} accountPath="assets.checking" proposed={[]} />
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
        note: null,
        amount: "-12.9900",
        prior_status: "posted",
        at: "2026-11-06T12:00:00Z",
        by: null,
      },
      ...over,
    });

  it("voids with a plain confirm, no reason and no note needed (#1574)", async () => {
    mockApi({
      "GET /categories": ok([]),
      "GET /accounts": ok([]),
      "POST /transactions/{tx_id}/void": ok({}),
    });
    const { user } = renderRow(bankRow());
    await chooseRowAction(user, "Streamco", "Void…");
    const form = screen.getByRole("form", { name: "Void this transaction" });
    expect(within(form).queryByRole("combobox")).not.toBeInTheDocument();
    await user.click(within(form).getByRole("button", { name: "Void" }));
    await waitFor(() =>
      expect(apiMock.POST).toHaveBeenCalledWith("/transactions/{tx_id}/void", {
        params: { path: { tx_id: "tx-dup" } },
        body: { dry_run: false },
      }),
    );
  });

  it("offers Void… right after Split… in the row's menu", async () => {
    mockApi({ "GET /categories": ok([]), "GET /accounts": ok([]) });
    const { user } = renderRow(bankRow());
    await user.click(screen.getByRole("button", { name: "More actions for Streamco" }));
    const items = await screen.findAllByRole("menuitem");
    expect(items.map((i) => i.textContent)).toEqual(["Edit transaction…", "Find transfer…", "Split…", "Void…"]);
  });

  it("sends an optional note, and shows the server's refusal", async () => {
    mockApi({
      "GET /categories": ok([]),
      "GET /accounts": ok([]),
      "POST /transactions/{tx_id}/void": fail(422, "this row is matched to e-1: reject proposal m-1 first, then void it"),
    });
    const { user } = renderRow(bankRow());
    await chooseRowAction(user, "Streamco", "Void…");
    const form = screen.getByRole("form", { name: "Void this transaction" });
    await user.type(within(form).getByRole("textbox", { name: "Note (optional)" }), "test charge");
    await user.click(within(form).getByRole("button", { name: "Void" }));
    expect(await screen.findByText(/reject proposal m-1 first/)).toBeInTheDocument();
    expect(apiMock.POST).toHaveBeenCalledWith("/transactions/{tx_id}/void", {
      params: { path: { tx_id: "tx-dup" } },
      body: { dry_run: false, note: "test charge" },
    });
  });

  it("offers no Void on a transfer, a split or Purser's own entries", async () => {
    mockApi({ "GET /categories": ok([]), "GET /accounts": ok([]) });
    for (const t of [
      bankRow({ id: "a", is_transfer: true, transfer_account_path: "assets.savings" }),
      bankRow({ id: "b", split_lines: 2, category_path: null }),
      bankRow({ id: "c", starting_balance: true }),
      bankRow({ id: "d", status: "expected" }),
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
    expect(screen.getByText("Voided")).toBeInTheDocument();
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

  it("shows a voided row's note in the tooltip of its Voided badge", async () => {
    mockApi({ "GET /categories": ok([]), "GET /accounts": ok([]) });
    const { user } = renderRow(voidedRow({ void: { ...voidedRow().void!, note: "test charge" } }));
    expect(screen.queryByText("test charge")).not.toBeInTheDocument();
    await user.hover(screen.getByText("Voided"));
    expect(await screen.findByRole("tooltip")).toHaveTextContent("test charge");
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
      "GET /accounts/{account_id}/charts/balance": balanceChartRoute,
      "GET /accounts/{account_id}/holdings/summary": ok(holdingsSummaryOut()),
      "GET /holdings/portfolio": ok(portfolioOut()),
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

describe("AccountRegister Match… (#1042)", () => {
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
      "GET /accounts/{account_id}/charts/balance": balanceChartRoute,
      "GET /accounts/{account_id}/holdings/summary": ok(holdingsSummaryOut()),
      "GET /holdings/portfolio": ok(portfolioOut()),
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
      "POST /matching/link-preview": ok(linkPreview()),
    });
    const { user } = render();
    expect(await screen.findByText("waiting for its bank transaction")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Match…" }));
    expect(await screen.findByRole("heading", { name: "Match split entries on Example 401(k)" })).toBeInTheDocument();
    expect(apiMock.GET).toHaveBeenCalledWith("/merges", { params: { query: { account: "acct-401k" } } });
    for (const name of [/EXAMPLE PAYROLL/, /EXAMPLE BONUS/, /EXAMPLE PLAN CONTRIBUTION/])
      await user.click(screen.getByRole("checkbox", { name }));
    await user.click(screen.getByRole("button", { name: "Preview" }));
    await user.click(await screen.findByRole("button", { name: "Match" }));
    expect(await screen.findByText("Matched. The bank transaction is now the record of 2 split entries.")).toBeInTheDocument();
    expect(apiMock.POST).toHaveBeenLastCalledWith("/merges", {
      body: expect.objectContaining({ dry_run: false, account: "acct-401k" }),
    });
  });

  it("is offered on a fed account whose waiting entries are on another page", async () => {
    world([instanceRow()]);
    mockApi({
      "GET /accounts/{account_id}": ok(
        accountOut({ id: "acct-401k", path: "assets.retirement", connection_id: "conn-1", feed_provider: "simplefin" }),
      ),
      "GET /connections": ok([]),
      "GET /merges": ok([splitEntriesOut()]),
    });
    render();
    expect(await screen.findByRole("button", { name: "Match…" })).toBeInTheDocument();
  });

  it("is not offered when nothing on the page waits for a bank transaction", async () => {
    world([instanceRow()]);
    render();
    await screen.findByText(/^Transfer to /, { selector: "td span" });
    expect(screen.queryByRole("button", { name: "Match…" })).not.toBeInTheDocument();
  });
});

describe("AccountRegister transfer recommendations (#1491)", () => {
  const candidateCalls = () =>
    apiMock.GET.mock.calls.filter(([path]) => path === "/matching/transfer-candidates").map(([, init]) => init);
  const bank = instanceRow({
    id: "t-old",
    status: "posted",
    origin: "import",
    schedule_id: null,
    is_transfer: false,
    transfer_account_path: null,
  });
  const routes = () =>
    mockApi({
      "GET /accounts/{account_id}": ok(accountOut({ id: "acct-1" })),
      "GET /accounts": ok([accountOut({ id: "acct-1" })]),
      "GET /categories": ok([]),
      "GET /accounts/{account_id}/charts/balance": balanceChartRoute,
      "GET /accounts/{account_id}/holdings/summary": ok(holdingsSummaryOut()),
      "GET /holdings/portfolio": ok(portfolioOut()),
      "GET /transactions": ok({ items: [bank], total: 1, has_more: false, limit: 50, offset: 0 }),
      "GET /matching/transfer-candidates": ok([
        transferCandidate({
          outgoing_id: "t-old",
          incoming_id: "t-far",
          incoming_account_name: "Reserve",
          incoming_date: "2025-03-02",
        }),
      ]),
      "GET /matching/proposed": ok([]),
      "POST /matching/link-preview": ok(linkPreview()),
      "POST /matching/confirm-transfer": ok({ merged_transaction_id: "tx-merged" }),
    });
  const open = () =>
    renderWithProviders(
      <Routes>
        <Route path="/accounts/:accountId" element={<AccountRegister />} />
      </Routes>,
      { route: "/accounts/acct-1" },
    );

  it("draws its rows without reading the candidate list", async () => {
    routes();
    open();
    await screen.findByText("Card payment");
    expect(candidateCalls()).toEqual([]);
    expect(screen.queryByText("Recommended transfer")).not.toBeInTheDocument();
  });

  it("finds an older row's pairs from its menu, for that row alone, and links one", async () => {
    routes();
    const { user } = open();
    await screen.findByText("Card payment");
    await chooseRowAction(user, "Card payment", "Find transfer…");
    await waitFor(() => expect(candidateCalls()).toEqual([{ params: { query: { transaction: "t-old" } } }]));
    const finder = await screen.findByRole("group", { name: "Find transfer" });
    expect(finder).toHaveTextContent("A transfer to Reserve, its date Mar 2, 2025");
    await user.click(within(finder).getByRole("button", { name: "Link transfer…" }));
    await user.click(await screen.findByRole("button", { name: "Link transfer" }));
    await waitFor(() =>
      expect(apiMock.POST).toHaveBeenCalledWith("/matching/confirm-transfer", {
        body: expect.objectContaining({ outgoing_id: "t-old", incoming_id: "t-far" }),
      }),
    );
  });
});

describe("AccountRegister page count (#1434)", () => {
  it("reads the rows without the count and the count beside them", async () => {
    let releaseCount: () => void = () => {};
    const countHeld = new Promise<void>((resolve) => { releaseCount = resolve; });
    mockApi({
      "GET /accounts/{account_id}": ok(accountOut({ id: "acct-1" })),
      "GET /accounts/{account_id}/charts/balance": balanceChartRoute,
      "GET /accounts/{account_id}/holdings/summary": ok(holdingsSummaryOut()),
      "GET /holdings/portfolio": ok(portfolioOut()),
      "GET /matching/transfer-candidates": ok([]),
      "GET /matching/proposed": ok([]),
      "GET /categories": ok([]),
      "GET /accounts": ok([]),
      "GET /transactions": async (init) => {
        const query = (init.params as { query: Record<string, unknown> }).query;
        if (query.include_total === false)
          return ok({ items: [instanceRow()], total: null, has_more: true, limit: 50, offset: 0 });
        if (query.needs_review) return ok({ items: [], total: 0, has_more: false, limit: 1, offset: 0 });
        await countHeld;
        return ok({ items: [instanceRow()], total: 120, has_more: true, limit: 1, offset: 0 });
      },
    });
    renderWithProviders(
      <Routes>
        <Route path="/accounts/:accountId" element={<AccountRegister />} />
      </Routes>,
      { route: "/accounts/acct-1" },
    );
    // The rows show while the count is still on its way.
    expect(await screen.findByText("Showing 1 to 1")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Next" })).toBeEnabled();
    expect(pageQueries()[0]).toMatchObject({ include_total: false });
    releaseCount();
    expect(await screen.findByText("Showing 1 to 1 of 120 transactions")).toBeInTheDocument();
  });
});
