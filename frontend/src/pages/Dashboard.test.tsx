import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it } from "vitest";
import { apiMock, mockApi, ok, fail } from "../test/api";
import { accountOut, netWorthChartOut } from "../test/fixtures";
import { connectionOut, routeOverview } from "../test/overview";
import { renderWithProviders } from "../test/render";
import { meQuery } from "../lib/me";
import Dashboard from "./Dashboard";

/** Everything the Dashboard reads, quiet: no accounts, no connection, no
 * history, nothing that needs attention (src/test/overview.ts). */
function quietDashboard() {
  routeOverview();
}

describe("Dashboard — layout (#826)", () => {
  it("opens with the Overview title and the ledger day", async () => {
    quietDashboard();
    renderWithProviders(<Dashboard />);
    expect(screen.getByRole("heading", { level: 1, name: "Overview" })).toBeInTheDocument();
    expect(await screen.findByText("Tuesday, November 17, 2026")).toBeInTheDocument();
  });

  it("puts the cards in order: net worth, needs attention, spending and coming up, recent", async () => {
    quietDashboard();
    renderWithProviders(<Dashboard />);
    await screen.findByText("All clear.");
    const names = screen
      .getAllByRole("region")
      .map((r) => r.getAttribute("aria-label"))
      .filter((n) => ["Net worth", "Needs attention", "Spending this month", "Coming up", "Recent transactions"].includes(n ?? ""));
    expect(names).toEqual(["Net worth", "Needs attention", "Spending this month", "Coming up", "Recent transactions"]);
  });

  it("shows empty states on an instance with nothing in it, never empty charts", async () => {
    quietDashboard();
    renderWithProviders(<Dashboard />);
    expect(await screen.findByText("No transactions yet: net worth history starts with the first one.")).toBeInTheDocument();
    expect(await screen.findByText("No spending yet this month.")).toBeInTheDocument();
    expect(await screen.findByText(/Nothing expected in the next 30 days/)).toBeInTheDocument();
    expect(await screen.findByText(/No transactions yet\. Connect a bank feed/)).toBeInTheDocument();
    expect(await screen.findByText(/No accounts yet/)).toBeInTheDocument();
    expect(screen.queryByRole("img")).not.toBeInTheDocument();
    expect(screen.queryByText(/Bank feed/)).not.toBeInTheDocument();
  });

  it("keeps the accounts card below lg only, where the sidebar is a drawer", async () => {
    quietDashboard();
    renderWithProviders(<Dashboard />);
    expect(screen.getByTestId("overview-accounts")).toHaveClass("lg:hidden");
  });

  it("gives a member the bank feed line and Sync now (decision 237), but no setup reads", async () => {
    routeOverview({ connections: [connectionOut()] });
    const view = renderWithProviders(<Dashboard />);
    view.queryClient.setQueryData(meQuery.queryKey, { scopes: ["read", "write"] } as never);
    expect(await screen.findByRole("link", { name: /Bank feed synced/ })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Sync now" })).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Finish setting up" })).not.toBeInTheDocument();
  });
});

describe("Dashboard — Needs attention", () => {
  it("shows the Needs attention preview, all clear when nothing counts (#750)", async () => {
    quietDashboard();
    renderWithProviders(<Dashboard />);
    const card = await screen.findByRole("region", { name: "Needs attention" });
    expect(await within(card).findByText("All clear.")).toBeInTheDocument();
    expect(apiMock.GET).toHaveBeenCalledWith("/attention/summary", { params: { query: {} } });
  });
});

describe("Dashboard accounts", () => {
  it("shows a failed account load as an error, not as no accounts", async () => {
    quietDashboard();
    mockApi({ "GET /accounts": fail(500, "database unavailable") });
    renderWithProviders(<Dashboard />);

    expect(
      await screen.findByText("Could not load accounts: database unavailable"),
    ).toBeInTheDocument();
    expect(screen.queryByText(/No accounts yet/)).not.toBeInTheDocument();
  });

  it("shows liabilities with the same sign as the liability rows (#540)", async () => {
    quietDashboard();
    mockApi({
      "GET /charts/net-worth": ok(netWorthChartOut({ net_worth: "1120.00", assets: "1500.00", liabilities: "-380.00" })),
      "GET /accounts": ok([
        accountOut({
          id: "a-cc",
          name: "Card",
          path: "liabilities.card",
          type: "credit_card",
          balance: "-380.0000",
        }),
      ]),
    });
    renderWithProviders(<Dashboard />);

    const tile = await screen.findByRole("region", { name: "Liabilities" });
    expect(await within(tile).findByText("-$380.00")).toBeInTheDocument();
    const row = (await screen.findByRole("link", { name: "Card" })).closest("tr")!;
    expect(within(row).getByText("-$380.00")).toBeInTheDocument();
    expect(within(screen.getByRole("region", { name: "Net worth" })).getByText("$1,120.00")).toBeInTheDocument();
  });

  it("keeps a compact summary: name and balance, and a link to all accounts (#542)", async () => {
    quietDashboard();
    mockApi({
      "GET /accounts": ok([
        accountOut({ id: "a-cc", name: "Rewards Card", path: "liabilities.card", type: "credit_card", balance: "-12.5000" }),
      ]),
    });
    renderWithProviders(<Dashboard />);

    const row = (await screen.findByRole("link", { name: "Rewards Card" })).closest("tr")!;
    expect(within(row).getByRole("link")).toHaveAttribute("href", "/accounts/a-cc");
    expect(within(row).getByText("-$12.50")).toBeInTheDocument();
    expect(within(row).queryByText("liabilities.card")).not.toBeInTheDocument();
    const headers = screen.getAllByRole("columnheader").map((h) => h.textContent);
    expect(headers).toEqual(["Account", "Balance"]);
    expect(screen.getByRole("link", { name: "All accounts" })).toHaveAttribute("href", "/accounts");
    // Hidden and closed accounts are the Accounts page's toggles.
    expect(screen.queryByLabelText("Show hidden")).not.toBeInTheDocument();
  });
});

describe("Dashboard — accounts grouped by kind (#593)", () => {
  const mixed = [
    accountOut({ id: "a-loan", name: "Mortgage", path: "liabilities.mortgage", type: "loan", balance: "-250000.0000" }),
    accountOut({ id: "a-chk", name: "Checking", path: "assets.checking", type: "checking", balance: "1200.5000" }),
    accountOut({ id: "a-brk", name: "Brokerage", path: "assets.brokerage", type: "brokerage", balance: "5000.0000" }),
    accountOut({ id: "a-sav", name: "Savings", path: "assets.savings", type: "savings", balance: "800.2500" }),
    accountOut({
      id: "a-house", name: "House", path: "assets.house", type: "property", balance: "400000.0000",
      equity: "150000.0000", secured_loan_ids: ["a-loan"],
    }),
    accountOut({ id: "a-cc", name: "Card", path: "liabilities.card", type: "credit_card", balance: "-99.9900" }),
  ];

  beforeEach(() => window.localStorage.clear());

  it("orders groups Banking, Credit cards, Investments, Property, Loans with exact subtotals", async () => {
    quietDashboard();
    mockApi({ "GET /accounts": ok(mixed) });
    renderWithProviders(<Dashboard />);

    await screen.findByRole("link", { name: "Mortgage" });
    const groups = screen.getAllByRole("button", { expanded: true }).map((b) => b.textContent);
    expect(groups).toEqual([
      "Banking· 2",
      "Credit cards· 1",
      "Investments· 1",
      "Property· 1",
      "Loans· 1",
    ]);
    const banking = screen.getByRole("rowgroup", { name: "Banking" });
    // 1200.50 + 800.25, added as decimals.
    expect(within(banking).getByText("$2,000.75")).toBeInTheDocument();
    expect(within(banking).getByRole("link", { name: "Checking" })).toBeInTheDocument();
    expect(within(banking).getByRole("link", { name: "Savings" })).toBeInTheDocument();
    const loans = screen.getByRole("rowgroup", { name: "Loans" });
    expect(within(loans).getAllByText("-$250,000.00")).toHaveLength(2); // subtotal and row
  });

  it("lists a group's favorites first, each with its star (#1580)", async () => {
    quietDashboard();
    const accounts = mixed.map((a) => (a.id === "a-sav" ? { ...a, favorite_at: "2026-12-24T12:00:00Z" } : a));
    mockApi({ "GET /accounts": ok(accounts) });
    renderWithProviders(<Dashboard />);
    const banking = await screen.findByRole("rowgroup", { name: "Banking" });
    expect(within(banking).getAllByRole("link").map((l) => l.textContent)).toEqual(["Savings", "Checking"]);
    expect(screen.getAllByText("Favorite,")).toHaveLength(1);
  });

  it("shows a secured asset's equity under its name", async () => {
    quietDashboard();
    mockApi({ "GET /accounts": ok(mixed) });
    renderWithProviders(<Dashboard />);

    const property = await screen.findByRole("rowgroup", { name: "Property" });
    expect(within(property).getByText("Equity $150,000.00")).toBeInTheDocument();
  });

  it("collapses a group to its subtotal and remembers it", async () => {
    quietDashboard();
    mockApi({ "GET /accounts": ok(mixed) });
    const { unmount } = renderWithProviders(<Dashboard />);

    const toggle = await screen.findByRole("button", { name: /^Banking/ });
    await userEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByRole("link", { name: "Checking" })).not.toBeInTheDocument();
    expect(within(screen.getByRole("rowgroup", { name: "Banking" })).getByText("$2,000.75")).toBeInTheDocument();

    unmount();
    renderWithProviders(<Dashboard />);
    expect(await screen.findByRole("button", { name: /^Banking/ })).toHaveAttribute("aria-expanded", "false");
    // Other groups stay open.
    expect(screen.getByRole("link", { name: "Card" })).toBeInTheDocument();
  });

  it("puts an unknown account type in Other rather than dropping it", async () => {
    quietDashboard();
    mockApi({
      "GET /accounts": ok([accountOut({ id: "a-x", name: "Mystery", path: "assets.mystery", type: "crypto_wallet", balance: "1.0000" })]),
    });
    renderWithProviders(<Dashboard />);

    const other = await screen.findByRole("rowgroup", { name: "Other" });
    expect(within(other).getByRole("link", { name: "Mystery" })).toBeInTheDocument();
  });
});

describe("Dashboard — first-run checklist (#539)", () => {
  it("shows the checklist to an admin with setup left to do", async () => {
    quietDashboard();
    mockApi({
      "GET /config": ok({
        encryption: {
          field_encryption_active: true,
          canary_ok: true,
          key_fingerprint: "abcd1234",
          key_acknowledged_at: null,
          encrypted_scopes: [],
        },
      }),
      "GET /connections": ok([]),
      "GET /tokens": ok([]),
    });
    const view = renderWithProviders(<Dashboard />);
    view.queryClient.setQueryData(meQuery.queryKey, { scopes: ["read", "write", "admin"] } as never);

    const card = await screen.findByRole("region", { name: "Finish setting up" });
    expect(within(card).getByRole("link", { name: "Show and record the key" })).toBeInTheDocument();
  });

  it("never reads setup state for a non-admin session", async () => {
    quietDashboard();
    const view = renderWithProviders(<Dashboard />);
    view.queryClient.setQueryData(meQuery.queryKey, { scopes: ["read", "write"] } as never);

    await screen.findByText(/No accounts yet/);
    expect(screen.queryByRole("region", { name: "Finish setting up" })).not.toBeInTheDocument();
    // An unrouted GET /config, /connections or /tokens would fail the test.
  });
});
