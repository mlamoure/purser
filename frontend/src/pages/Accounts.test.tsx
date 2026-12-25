import { screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { apiMock, fail, mockApi, ok } from "../test/api";
import { accountOut } from "../test/fixtures";
import { connectionOut, syncEntry, syncFailure } from "../test/overview";
import { hoverTip } from "../test/tooltip";
import { renderWithProviders } from "../test/render";
import Accounts from "./Accounts";

const accountQueries = () =>
  apiMock.GET.mock.calls
    .filter(([path]) => path === "/accounts")
    .map(([, init]) => (init as { params: { query: Record<string, unknown> } }).params.query);

// No bank connection unless a test routes its own: the page reads them for
// Sync now (#1203).
beforeEach(() => mockApi({ "GET /connections": ok([]) }));

describe("Accounts page (#542)", () => {
  it("leads with the account name, its type on the icon, the path second, then where it syncs from (#541, #1489)", async () => {
    mockApi({
      "GET /accounts": ok([
        accountOut({ id: "a-cc", name: "Rewards Card", path: "liabilities.card", type: "credit_card", balance: "-380.0000" }),
      ]),
    });
    renderWithProviders(<Accounts />);

    const row = (await screen.findByRole("link", { name: "Rewards Card" })).closest("tr")!;
    const cells = within(row).getAllByRole("cell");
    // The first cell is the name (a link to the register), the path below it.
    expect(within(cells[0]).getByRole("link")).toHaveAttribute("href", "/accounts/a-cc");
    expect(cells[0].textContent).toBe("Rewards Cardliabilities.card");
    // The type is the icon's: named on hover and to a screen reader, never
    // repeated in words (#1489).
    const icon = within(row).getByRole("img", { name: "Credit card" });
    expect((await hoverTip(icon)).textContent).toBe("Credit card");
    expect(within(row).queryByText("Credit card")).not.toBeInTheDocument();
    expect(within(row).queryByText("credit_card")).not.toBeInTheDocument();
    expect(cells.slice(1).map((c) => c.textContent)).toEqual(["Entered by hand", "", "-$380.00"]);
    const headers = screen.getAllByRole("columnheader").map((h) => h.textContent);
    expect(headers).toEqual(["Account", "Synced through", "Last synced", "Balance"]);
  });

  it("says where a fed account syncs from and when, in the account page's words (#1489)", async () => {
    const fetched = new Date(Date.now() - 2 * 3_600_000).toISOString();
    mockApi({
      "GET /connections": ok([connectionOut({ id: "conn-1", last_fetch_at: fetched })]),
      "GET /accounts": ok([
        accountOut({ id: "a-chk", name: "Everyday", connection_id: "conn-1", feed_provider: "simplefin" }),
      ]),
    });
    renderWithProviders(<Accounts />);
    const row = (await screen.findByRole("link", { name: "Everyday" })).closest("tr")!;
    const cells = within(row).getAllByRole("cell");
    expect(cells[1].textContent).toBe("SimpleFIN");
    await waitFor(() => expect(cells[2].textContent).toMatch(/, \d{1,2}:\d{2} [AP]M · 2 hours ago$/));
  });

  it("lists investment accounts under their groups, each with its subtotal (#1343)", async () => {
    mockApi({
      "GET /accounts": ok([
        accountOut({ id: "i-1", name: "Example IRA", type: "brokerage", investment_group: "retirement",
          path: "assets.ira", balance: "2000.0000" }),
        accountOut({ id: "i-2", name: "Example Brokerage", type: "brokerage", investment_group: "brokerage",
          path: "assets.brokerage", balance: "500.0000" }),
      ]),
    });
    renderWithProviders(<Accounts />);
    const group = await screen.findByRole("rowgroup", { name: "Investments" });
    const rows = within(group).getAllByRole("row").map((r) => r.textContent);
    expect(rows[1]).toBe("Brokerage$500.00");
    expect(rows[2]).toContain("Example Brokerage");
    expect(rows[3]).toBe("Retirement$2,000.00");
    expect(rows[4]).toContain("Example IRA");
  });

  it("lists a group's favorites first, each with its star (#1580)", async () => {
    mockApi({
      "GET /accounts": ok([
        accountOut({ id: "a-1", name: "Bills", path: "assets.bills" }),
        accountOut({ id: "a-2", name: "Vacation", path: "assets.vacation", favorite_at: "2026-12-24T12:00:00Z" }),
      ]),
    });
    renderWithProviders(<Accounts />);
    const group = await screen.findByRole("rowgroup", { name: "Banking" });
    expect(within(group).getAllByRole("link").map((l) => l.textContent)).toEqual(["Vacation", "Bills"]);
    const star = within(group).getByText("Favorite,");
    expect(star.closest("tr")).toBe(screen.getByRole("link", { name: "Vacation" }).closest("tr"));
  });

  it("loads hidden and closed accounts only when asked, and badges them", async () => {
    mockApi({
      "GET /accounts": (init) => {
        const q = init.params?.query ?? {};
        return ok([
          accountOut({ id: "a-1", name: "Everyday Checking" }),
          ...(q.include_hidden ? [accountOut({ id: "a-2", name: "Old Wallet", hidden_at: "2026-10-01T00:00:00Z" })] : []),
          ...(q.include_closed ? [accountOut({ id: "a-3", name: "Closed Savings", closed_at: "2026-09-01T00:00:00Z" })] : []),
        ]);
      },
    });
    const { user } = renderWithProviders(<Accounts />);

    await screen.findByRole("link", { name: "Everyday Checking" });
    expect(accountQueries()[0]).toEqual({ include_balances: true, include_hidden: false, include_closed: false });
    expect(screen.queryByText("Old Wallet")).not.toBeInTheDocument();

    await user.click(screen.getByLabelText("Show hidden"));
    const hidden = (await screen.findByRole("link", { name: "Old Wallet" })).closest("tr")!;
    expect(within(hidden).getByText("hidden")).toBeInTheDocument();

    await user.click(screen.getByLabelText("Show closed"));
    const closed = (await screen.findByRole("link", { name: "Closed Savings" })).closest("tr")!;
    expect(within(closed).getByText("closed")).toBeInTheDocument();
    await waitFor(() =>
      expect(accountQueries()).toContainEqual({ include_balances: true, include_hidden: true, include_closed: true }),
    );
  });

  it("shows a failed load as an error and an empty ledger as such", async () => {
    mockApi({ "GET /accounts": fail(500, "database unavailable") });
    renderWithProviders(<Accounts />);
    expect(await screen.findByText("Could not load accounts: database unavailable")).toBeInTheDocument();
    expect(screen.queryByText(/No accounts yet/)).not.toBeInTheDocument();
  });

  it("says there are no accounts yet", async () => {
    mockApi({ "GET /accounts": ok([]) });
    renderWithProviders(<Accounts />);
    expect(await screen.findByText(/No accounts yet/)).toBeInTheDocument();
  });
});

describe("Accounts page — grouped like the Dashboard (#617)", () => {
  const ACCOUNTS_KEY = "purser.accounts.collapsedGroups";
  const DASHBOARD_KEY = "purser.dashboard.collapsedGroups";
  const mixed = [
    accountOut({ id: "a-loan", name: "Mortgage", path: "liabilities.mortgage", type: "loan", balance: "-250000.0000" }),
    accountOut({ id: "a-chk", name: "Checking", path: "assets.checking", type: "checking", balance: "1200.5000" }),
    accountOut({ id: "a-brk", name: "Brokerage", path: "assets.brokerage", type: "brokerage", balance: "5000.0000" }),
    accountOut({ id: "a-sav", name: "Savings", path: "assets.savings", type: "savings", balance: "800.2500" }),
    accountOut({
      id: "a-car", name: "Family Car", path: "assets.car", type: "property", balance: "18000.0000",
      asset: { kind: "car", acquired_on: null, description: null, stale: false },
    }),
    accountOut({ id: "a-cc", name: "Card", path: "liabilities.card", type: "credit_card", balance: "-99.9900" }),
    accountOut({ id: "a-x", name: "Mystery", path: "assets.mystery", type: "crypto_wallet", balance: "1.0000" }),
  ];
  const groupNames = () =>
    screen.getAllByRole("button", { expanded: true }).concat(screen.queryAllByRole("button", { expanded: false }))
      .map((b) => b.textContent);

  beforeEach(() => window.localStorage.clear());
  afterEach(() => vi.restoreAllMocks());

  it("puts each row in the Dashboard's groups, in order, with exact subtotals and the page's detail", async () => {
    mockApi({ "GET /accounts": ok(mixed) });
    renderWithProviders(<Accounts />);

    await screen.findByRole("link", { name: "Mortgage" });
    expect(groupNames()).toEqual([
      "Banking· 2",
      "Credit cards· 1",
      "Investments· 1",
      "Property· 1",
      "Loans· 1",
      "Other· 1",
    ]);
    const banking = screen.getByRole("rowgroup", { name: "Banking" });
    // 1200.50 + 800.25, added as decimals; the header row then the API's order.
    expect(within(banking).getByText("$2,000.75")).toBeInTheDocument();
    expect(within(banking).getAllByRole("link").map((l) => l.textContent)).toEqual(["Checking", "Savings"]);
    const property = screen.getByRole("rowgroup", { name: "Property" });
    const car = within(property).getByRole("link", { name: "Family Car" }).closest("tr")!;
    expect(within(car).getByRole("img", { name: "Car" })).toBeInTheDocument();
    expect(within(car).getByText("assets.car")).toBeInTheDocument();
    expect(within(screen.getByRole("rowgroup", { name: "Other" })).getByRole("link", { name: "Mystery" })).toBeInTheDocument();
    const loans = screen.getByRole("rowgroup", { name: "Loans" });
    expect(within(loans).getAllByText("-$250,000.00")).toHaveLength(2); // subtotal and row
    expect(screen.getAllByRole("columnheader").map((h) => h.textContent)).toEqual([
      "Account",
      "Synced through",
      "Last synced",
      "Balance",
    ]);
  });

  it("says Mixed currencies rather than adding dollars to euros", async () => {
    mockApi({
      "GET /accounts": ok([
        accountOut({ id: "a-usd", name: "Dollar Checking", balance: "100.0000" }),
        accountOut({ id: "a-eur", name: "Euro Checking", currency: "EUR", balance: "50.0000" }),
      ]),
    });
    renderWithProviders(<Accounts />);

    const banking = await screen.findByRole("rowgroup", { name: "Banking" });
    expect(await within(banking).findByText("Mixed currencies")).toBeInTheDocument();
    expect(within(banking).getByText("€50.00")).toBeInTheDocument();
  });

  it("collapses a group to its subtotal and remembers it under its own key, not the Dashboard's", async () => {
    window.localStorage.setItem(DASHBOARD_KEY, JSON.stringify(["loans"]));
    mockApi({ "GET /accounts": ok(mixed) });
    const { user, unmount } = renderWithProviders(<Accounts />);

    // The Dashboard folded Loans; this page did not.
    expect(await screen.findByRole("link", { name: "Mortgage" })).toBeInTheDocument();
    const toggle = screen.getByRole("button", { name: /^Banking/ });
    await user.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByRole("link", { name: "Checking" })).not.toBeInTheDocument();
    expect(within(screen.getByRole("rowgroup", { name: "Banking" })).getByText("$2,000.75")).toBeInTheDocument();
    expect(JSON.parse(window.localStorage.getItem(ACCOUNTS_KEY)!)).toEqual(["banking"]);
    expect(JSON.parse(window.localStorage.getItem(DASHBOARD_KEY)!)).toEqual(["loans"]);

    unmount();
    renderWithProviders(<Accounts />);
    expect(await screen.findByRole("button", { name: /^Banking/ })).toHaveAttribute("aria-expanded", "false");
    expect(screen.getByRole("link", { name: "Card" })).toBeInTheDocument();
  });

  it("leaves every group open when the browser blocks storage, and still folds in memory", async () => {
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new DOMException("blocked", "SecurityError");
    });
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new DOMException("blocked", "SecurityError");
    });
    mockApi({ "GET /accounts": ok(mixed) });
    const { user } = renderWithProviders(<Accounts />);

    await screen.findByRole("link", { name: "Mortgage" });
    expect(screen.queryAllByRole("button", { expanded: false })).toEqual([]);
    const toggle = screen.getByRole("button", { name: /^Banking/ });
    await user.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "false");
  });

  it("shows hidden and closed accounts in their own type's group, the subtotal summing the rows shown", async () => {
    mockApi({
      "GET /accounts": (init) => {
        const q = init.params?.query ?? {};
        return ok([
          accountOut({ id: "a-1", name: "Everyday Checking", balance: "100.0000" }),
          accountOut({ id: "a-cc", name: "Rewards Card", path: "liabilities.card", type: "credit_card", balance: "-20.0000" }),
          ...(q.include_hidden
            ? [accountOut({ id: "a-2", name: "Old Card", path: "liabilities.old", type: "credit_card", balance: "-5.5000", hidden_at: "2026-10-01T00:00:00Z" })]
            : []),
          ...(q.include_closed
            ? [accountOut({ id: "a-3", name: "Closed Savings", path: "assets.closed", type: "savings", balance: "0.2500", closed_at: "2026-09-01T00:00:00Z" })]
            : []),
        ]);
      },
    });
    const { user } = renderWithProviders(<Accounts />);

    await screen.findByRole("link", { name: "Everyday Checking" });
    expect(within(screen.getByRole("rowgroup", { name: "Credit cards" })).getAllByText("-$20.00")).toHaveLength(2);

    await user.click(screen.getByLabelText("Show hidden"));
    const cards = screen.getByRole("rowgroup", { name: "Credit cards" });
    const old = (await within(cards).findByRole("link", { name: "Old Card" })).closest("tr")!;
    expect(within(old).getByText("hidden")).toBeInTheDocument();
    expect(within(cards).getByText("-$25.50")).toBeInTheDocument();

    await user.click(screen.getByLabelText("Show closed"));
    const banking = screen.getByRole("rowgroup", { name: "Banking" });
    const closed = (await within(banking).findByRole("link", { name: "Closed Savings" })).closest("tr")!;
    expect(within(closed).getByText("closed")).toBeInTheDocument();
    expect(within(banking).getByText("$100.25")).toBeInTheDocument();
  });
});

describe("Accounts page — Sync now (#1203)", () => {
  const routes = (connections: ReturnType<typeof connectionOut>[]) =>
    mockApi({ "GET /accounts": ok([accountOut({ id: "a-1", name: "Everyday Checking" })]), "GET /connections": ok(connections) });

  it("syncs every connection with one request and says what came in", async () => {
    routes([connectionOut({ id: "c-1" }), connectionOut({ id: "c-2", provider: "plaid", one_login: true })]);
    mockApi({
      "POST /connections/sync": ok([
        syncEntry({ connection_id: "c-1", accounts: [{ account_id: "a-1", imported: 4, balance_date: "2026-11-16" }] }),
        syncEntry({ connection_id: "c-2", provider: "plaid", accounts: [{ account_id: "a-2", imported: 0, balance_date: null }] }),
      ]),
    });
    const { user } = renderWithProviders(<Accounts />);
    const button = await screen.findByRole("button", { name: "Sync now" });
    expect((await hoverTip(button)).textContent).toBe("Syncs every connected account");
    await user.click(button);
    expect(await screen.findByRole("status")).toHaveTextContent("4 new transactions · 2 connections synced");
    expect(apiMock.POST).toHaveBeenCalledTimes(1);
    expect(apiMock.POST).toHaveBeenCalledWith("/connections/sync");
  });

  it("says Syncing… and is switched off while the request runs", async () => {
    routes([connectionOut()]);
    let finish: (reply: ReturnType<typeof ok>) => void = () => {};
    mockApi({ "POST /connections/sync": () => new Promise((resolve) => (finish = resolve)) });
    const { user } = renderWithProviders(<Accounts />);
    await user.click(await screen.findByRole("button", { name: "Sync now" }));
    expect(await screen.findByRole("button", { name: "Syncing…" })).toBeDisabled();
    finish(ok([syncEntry()]));
    expect(await screen.findByRole("status")).toHaveTextContent("No new transactions · 1 connection synced");
    expect(screen.getByRole("button", { name: "Sync now" })).toBeEnabled();
  });

  it("names a connection that failed by its provider, with the server's words, and counts the rest", async () => {
    routes([connectionOut({ id: "c-1" }), connectionOut({ id: "c-2" })]);
    mockApi({
      "POST /connections/sync": ok([
        syncFailure("c-1", "simplefin", "Bridge rate limit reached (24 fetches/day); try later"),
        syncEntry({ connection_id: "c-2", accounts: [{ account_id: "a-2", imported: 1, balance_date: null }] }),
      ]),
    });
    const { user } = renderWithProviders(<Accounts />);
    await user.click(await screen.findByRole("button", { name: "Sync now" }));
    expect(await screen.findByRole("status")).toHaveTextContent(
      "1 new transaction · 1 of 2 connections synced · SimpleFIN did not sync: Bridge rate limit reached (24 fetches/day); try later",
    );
  });

  it("links to Connections when a provider reported something with the sync", async () => {
    routes([connectionOut()]);
    mockApi({
      "POST /connections/sync": ok([syncEntry({ issues: [{ code: "con.auth", msg: "Example Bank needs a new login" }] })]),
    });
    const { user } = renderWithProviders(<Accounts />);
    await user.click(await screen.findByRole("button", { name: "Sync now" }));
    const line = await screen.findByRole("status");
    expect(line).toHaveTextContent("No new transactions · 1 connection synced · SimpleFIN reported with the latest sync: see Connections");
    expect(within(line).getByRole("link", { name: "see Connections" })).toHaveAttribute("href", "/settings/connections");
  });

  it("is switched off, saying when, once every connection has used the day's requests", async () => {
    const later = new Date(Date.now() + 3 * 3_600_000);
    routes([connectionOut({ next_fetch_at: later.toISOString() })]);
    renderWithProviders(<Accounts />);
    const button = await screen.findByRole("button", { name: "Sync now" });
    expect(button).toHaveAttribute("aria-disabled", "true");
    expect((await hoverTip(button)).textContent).toMatch(/^Today's requests are used\. Next request available .+\d{4}, .+\.$/);
  });

  it("offers no Sync now without a connection, or when every one is removed", async () => {
    routes([connectionOut({ status: "disabled" })]);
    renderWithProviders(<Accounts />);
    await screen.findByRole("link", { name: "Everyday Checking" });
    await waitFor(() => expect(apiMock.GET).toHaveBeenCalledWith("/connections"));
    expect(screen.queryByRole("button", { name: "Sync now" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Add asset" })).toBeInTheDocument();
  });
});
