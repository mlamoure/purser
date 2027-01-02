import { act, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import App, { pageTitle } from "./App";
import { afterReset } from "./pages/ResetPassword";
import { apiMock, fail, mockApi, ok } from "./test/api";
import { useLocation } from "react-router-dom";
import {
  accountOut,
  attentionSummaryOut,
  configOut,
  connectLinkOut,
  balanceChartRoute,
  holdingsSummaryOut,
  portfolioOut,
  networkOut,
  plaidStatusOut,
} from "./test/fixtures";
import { routeAttention } from "./test/attention";
import { renderWithProviders } from "./test/render";

const session = (scopes: string[]) => ({
  user: {
    id: "u-1",
    email: "admin@example.test",
    display_name: null,
    role: scopes.includes("admin") ? "admin" : "member",
    has_password: true,
    has_oidc: false,
    created_at: "2026-01-05T12:00:00Z",
  },
  token_name: "session:password:admin@example.test",
  scopes,
  redacted_reads: false,
  purser_version: "2027.1.0",
});

const ADMIN = ["read", "write", "admin"];
const MEMBER = ["read", "write"];

/** The router's current path and query, for asserting where a link lands. */
function Where() {
  const { pathname, search } = useLocation();
  return <output data-testid="where">{pathname + search}</output>;
}

/** A signed-in session. The sidebar lists the accounts on every page
 * (#818): none unless a test routes its own. */
function signedIn(scopes: string[], routes: Parameters<typeof mockApi>[0] = {}) {
  mockApi({
    "GET /auth/setup/status": ok({ setup_needed: false }),
    "GET /auth/me": ok(session(scopes)),
    "GET /accounts": ok([]),
    "GET /updates": ok({ available: null }),
    ...routes,
  });
}

const mainNav = () => screen.getByRole("navigation", { name: "Main" });
const settingsNav = () => screen.getByRole("navigation", { name: "Settings" });

describe("App shell", () => {
  it("says on every page when the copy was started inert (#813)", async () => {
    // The session read carries it (/selection reads nothing else).
    signedIn(ADMIN, { "GET /auth/me": ok({ ...session(ADMIN), inert: true }) });
    renderWithProviders(<App />, { route: "/selection" });
    expect(
      await screen.findByText("This copy is inert: no bank syncs and no outbound calls"),
    ).toHaveAttribute("role", "status");
  });

  it("shows no inert line on a live instance", async () => {
    signedIn(ADMIN);
    renderWithProviders(<App />, { route: "/selection" });
    await screen.findByRole("navigation", { name: "Main" });
    expect(screen.queryByText(/This copy is inert/)).not.toBeInTheDocument();
  });

  it("routes to the first-run wizard while setup is needed", async () => {
    mockApi({ "GET /auth/setup/status": ok({ setup_needed: true }) });
    renderWithProviders(<App />);

    expect(await screen.findByRole("heading", { name: "Welcome to Purser" })).toBeInTheDocument();
    expect(apiMock.GET).not.toHaveBeenCalledWith("/auth/me");
  });

  it("shows the sign-in page when there is no session", async () => {
    mockApi({
      "GET /auth/setup/status": ok({ setup_needed: false }),
      "GET /auth/me": fail(401, "not authenticated"),
      "GET /auth/methods": ok({ password: true, oidc: false }),
    });
    renderWithProviders(<App />);

    expect(await screen.findByRole("heading", { name: "Sign in to Purser" })).toBeInTheDocument();
    expect(screen.queryByRole("navigation")).not.toBeInTheDocument();
  });

  it("keeps the session when a page invalidates every query (#390)", async () => {
    // AccountRegister reads the session through useIsAdmin, and a register
    // action invalidates every query, which refetches "me". That refetch must
    // be App's real /auth/me call: a second observer's stub queryFn answered
    // null, and App fell back to the sign-in page.
    const account = accountOut({
      id: "acct-b",
      type: "brokerage",
      path: "assets.broker",
      holdings_source: "manual",
    });
    mockApi({
      "GET /auth/setup/status": ok({ setup_needed: false }),
      "GET /auth/me": ok(session(["read", "write", "admin"])),
      "GET /updates": ok({ available: null }),
      "GET /accounts": ok([]),
      "GET /accounts/{account_id}": ok(account),
      "GET /accounts/{account_id}/charts/balance": balanceChartRoute,
      "GET /accounts/{account_id}/holdings/summary": ok(holdingsSummaryOut()),
      "GET /holdings/portfolio": ok(portfolioOut()),
      "GET /transactions": ok({ items: [], total: 0, limit: 50, offset: 0 }),
      "GET /matching/transfer-candidates": ok([]),
      "GET /matching/proposed": ok([]),
      "GET /accounts/{account_id}/positions": ok([]),
      // The holdings rows read their agent pins (#1341 2c).
      "GET /agent-requests": ok([]),
    });
    const view = renderWithProviders(<App />, { route: "/accounts/acct-b" });
    // The holdings source sits behind the register's Account options (#824).
    await view.user.click(await screen.findByRole("button", { name: "Account options" }));
    await view.user.click(await screen.findByRole("menuitem", { name: "Holdings…" }));
    expect(await screen.findByLabelText("Holdings source")).toBeInTheDocument();
    const meCalls = () => apiMock.GET.mock.calls.filter(([path]) => path === "/auth/me").length;
    expect(meCalls()).toBe(1);

    await act(async () => {
      await view.queryClient.invalidateQueries();
    });

    await waitFor(() => expect(meCalls()).toBe(2));
    expect(screen.queryByRole("heading", { name: "Sign in to Purser" })).not.toBeInTheDocument();
    expect(screen.getByLabelText("Holdings source")).toBeInTheDocument();
  });

  it("names the sign-in tab", async () => {
    mockApi({
      "GET /auth/setup/status": ok({ setup_needed: false }),
      "GET /auth/me": fail(401, "not authenticated"),
      "GET /auth/methods": ok({ password: true, oidc: false }),
    });
    renderWithProviders(<App />);

    await screen.findByRole("heading", { name: "Sign in to Purser" });
    expect(document.title).toBe("Sign in · Purser");
  });
});

describe("source and licence links", () => {
  // Server routes, not SPA routes: /source redirects to PURSER_SOURCE_URL.
  const expectSourceLinks = () => {
    expect(screen.getByRole("link", { name: "Source code" })).toHaveAttribute("href", "/source");
    expect(screen.getByRole("link", { name: "Third-party licences" })).toHaveAttribute(
      "href",
      "/third-party-licenses.txt",
    );
    expect(screen.getByRole("link", { name: "PolyForm Noncommercial 1.0.0" })).toHaveAttribute(
      "href",
      "https://polyformproject.org/licenses/noncommercial/1.0.0",
    );
  };

  it("links the source from the first-run wizard", async () => {
    mockApi({ "GET /auth/setup/status": ok({ setup_needed: true }) });
    renderWithProviders(<App />);

    await screen.findByRole("heading", { name: "Welcome to Purser" });
    expectSourceLinks();
  });

  it("links the source from the sign-in page", async () => {
    mockApi({
      "GET /auth/setup/status": ok({ setup_needed: false }),
      "GET /auth/me": fail(401, "not authenticated"),
      "GET /auth/methods": ok({ password: true, oidc: false }),
    });
    renderWithProviders(<App />);

    await screen.findByRole("heading", { name: "Sign in to Purser" });
    expectSourceLinks();
  });

  it("links the source from every signed-in page", async () => {
    mockApi({
      "GET /auth/setup/status": ok({ setup_needed: false }),
      "GET /auth/me": ok(session(["read", "write"])),
      "GET /users": ok([]),
      "GET /accounts": ok([]),
    });
    renderWithProviders(<App />, { route: "/users" });

    await screen.findByRole("link", { name: "Overview" });
    expectSourceLinks();
  });
});

describe("Primary navigation (#542, #818)", () => {
  it.each([
    ["an admin", ADMIN],
    ["a member", MEMBER],
  ])("offers %s the sections, the accounts, Import, Settings and Log out", async (_who, scopes) => {
    // /selection without ids reads nothing: the shell alone is under test.
    signedIn(scopes);
    renderWithProviders(<App />, { route: "/selection" });

    await screen.findByRole("navigation", { name: "Main" });
    expect(await within(mainNav()).findByText("No accounts yet.")).toBeInTheDocument();
    const links = within(mainNav()).getAllByRole("link").map((l) => l.textContent);
    expect(links).toEqual([
      "Overview",
      "Needs attention",
      "Transactions",
      "Spending",
      "Bills & income",
      "Budgets",
      "Investments",
      "All accounts",
      "Import",
      "Settings",
      "admin@example.test",
    ]);
    expect(within(mainNav()).getByRole("button", { name: "Log out" })).toBeInTheDocument();
  });

  it("opens the Accounts page from the sidebar, current and named", async () => {
    signedIn(ADMIN, {
      "GET /accounts": ok([accountOut({ id: "a-1", name: "Everyday Checking" })]),
      "GET /connections": ok([]),
    });
    renderWithProviders(<App />, { route: "/accounts" });

    // The account is in the sidebar and on the page, from one read.
    await screen.findByRole("navigation", { name: "Main" });
    expect(await within(mainNav()).findByRole("link", { name: /^Everyday Checking/ })).toHaveAttribute(
      "href",
      "/accounts/a-1",
    );
    expect(await screen.findAllByRole("link", { name: "Everyday Checking" })).not.toHaveLength(0);
    expect(apiMock.GET.mock.calls.filter(([path]) => path === "/accounts")).toHaveLength(1);
    expect(within(mainNav()).getByRole("link", { name: "All accounts" })).toHaveAttribute("aria-current", "page");
    // "/" matches exactly: Overview is not current on every page.
    expect(within(mainNav()).getByRole("link", { name: "Overview" })).not.toHaveAttribute("aria-current");
    await waitFor(() => expect(document.title).toBe("Accounts · Purser"));
  });

  it("opens the Budgets page from the sidebar, after Bills & income (#706)", async () => {
    signedIn(MEMBER, { "GET /budgets": ok([]), "GET /categories": ok([]) });
    const { user } = renderWithProviders(<App />, { route: "/selection" });

    await screen.findByRole("navigation", { name: "Main" });
    await user.click(within(mainNav()).getByRole("link", { name: "Budgets" }));
    expect(await screen.findByRole("heading", { name: "Budgets", level: 1 })).toBeInTheDocument();
    expect(within(mainNav()).getByRole("link", { name: "Budgets" })).toHaveAttribute("aria-current", "page");
    await waitFor(() => expect(document.title).toBe("Budgets · Purser"));
  });

  it("searches every account from the sidebar, on Transactions", async () => {
    signedIn(MEMBER, {
      "GET /transactions": ok({ items: [], total: 0, limit: 50, offset: 0 }),
      "GET /categories": ok([]),
    });
    const { user } = renderWithProviders(
      <>
        <App />
        <Where />
      </>,
      { route: "/selection" },
    );

    await user.type(
      within(await screen.findByRole("navigation", { name: "Main" })).getByRole("searchbox", {
        name: "Search every account",
      }),
      "coffee shop{Enter}",
    );
    await waitFor(() => expect(screen.getByTestId("where")).toHaveTextContent("/transactions?q=coffee+shop"));
    expect(await screen.findByLabelText("Search transactions")).toHaveValue("coffee shop");
    expect(within(mainNav()).getByRole("link", { name: "Transactions" })).toHaveAttribute("aria-current", "page");
    await waitFor(() => expect(document.title).toBe("Transactions · Purser"));
  });

  it("opens the Spending report (#828)", async () => {
    // An instance with no categorized spending: the report's one empty state.
    signedIn(MEMBER, {
      "GET /spending/summary": ok({
        group_by: "category",
        start: null,
        end: null,
        category: null,
        rollup: true,
        groups: [],
        grand_total: "0",
        group_count: 0,
        truncated: false,
      }),
    });
    renderWithProviders(<App />, { route: "/spending" });

    expect(await screen.findByRole("heading", { name: "Spending", level: 1 })).toBeInTheDocument();
    expect(await screen.findByRole("heading", { name: "No categorized spending yet" })).toBeInTheDocument();
    expect(within(mainNav()).getByRole("link", { name: "Spending" })).toHaveAttribute("aria-current", "page");
    await waitFor(() => expect(document.title).toBe("Spending · Purser"));
  });

  it("moves an old Holdings link to Investments (#1343)", async () => {
    signedIn(MEMBER, { "GET /holdings/portfolio": ok(portfolioOut()) });
    renderWithProviders(<App />, { route: "/holdings" });
    expect(await screen.findByRole("heading", { name: "Investments", level: 1 })).toBeInTheDocument();
    expect(within(mainNav()).getByRole("link", { name: "Investments" })).toHaveAttribute("aria-current", "page");
  });

  it.each([
    ["/", "Overview"],
    ["/transactions", "Transactions"],
    ["/spending", "Spending"],
    ["/schedules", "Bills & income"],
    ["/investments", "Investments"],
    ["/needs-attention", "Needs attention"],
    ["/accounts", "Accounts"],
    ["/accounts/a-1", null],
  ])("names the tab of %s after its label", (path, title) => {
    expect(pageTitle(path)).toBe(title);
  });
});

describe("Needs attention in the navigation (#750)", () => {
  it("carries the counted number on its link, with words for a screen reader", async () => {
    signedIn(MEMBER, {
      "GET /attention/summary": ok(
        attentionSummaryOut({ counts: { late_bills: 3, uncategorized: 371 }, recent: 5, kinds: { schedule: 4 } }),
      ),
    });
    renderWithProviders(<App />, { route: "/selection" });
    // 3 late bills + 5 recent uncategorized; recommendations never count.
    const link = await within(await screen.findByRole("navigation", { name: "Main" })).findByRole("link", {
      name: "Needs attention, 8 items",
    });
    expect(link).toHaveAttribute("href", "/needs-attention");
    // Folded behind Menu on a phone, the count rides on the Menu button.
    expect(screen.getByRole("button", { name: "Menu, 8 items" })).toBeInTheDocument();
    // One summary read serves every page.
    expect(apiMock.GET.mock.calls.filter(([path]) => path === "/attention/summary")).toHaveLength(1);
  });

  it("shows no number when nothing counts", async () => {
    signedIn(MEMBER, {
      "GET /attention/summary": ok(attentionSummaryOut({ kinds: { schedule: 4 } })),
    });
    renderWithProviders(<App />, { route: "/selection" });
    await screen.findByRole("navigation", { name: "Main" });
    await waitFor(() => expect(apiMock.GET).toHaveBeenCalledWith("/attention/summary", expect.anything()));
    expect(within(mainNav()).getByRole("link", { name: "Needs attention" })).toBeInTheDocument();
  });

  it("opens the page from the nav, active and named", async () => {
    signedIn(MEMBER);
    routeAttention();
    const { user } = renderWithProviders(<App />, { route: "/selection" });
    await user.click(await within(await screen.findByRole("navigation", { name: "Main" })).findByRole("link", { name: "Needs attention" }));
    expect(await screen.findByRole("heading", { name: "Needs attention", level: 1 })).toBeInTheDocument();
    expect(within(mainNav()).getByRole("link", { name: "Needs attention" })).toHaveAttribute("aria-current", "page");
    await waitFor(() => expect(document.title).toBe("Needs attention · Purser"));
  });

  it("refreshes the count after a write anywhere", async () => {
    let counted = 2;
    signedIn(ADMIN, {
      "GET /attention/summary": () => ok(attentionSummaryOut({ counts: { late_bills: counted } })),
      "GET /config": ok(configOut()),
      "GET /config/network": ok(networkOut()),
      "PUT /config": ok(configOut({ attention_uncategorized_days: 30 })),
    });
    const { user } = renderWithProviders(<App />, { route: "/settings/general" });
    expect(await screen.findByRole("link", { name: "Needs attention, 2 items" })).toBeInTheDocument();
    counted = 1;
    await user.click((await screen.findAllByRole("button", { name: "Save" }))[0]);
    expect(await screen.findByRole("link", { name: "Needs attention, 1 item" })).toBeInTheDocument();
  });
});

describe("The reset page (#1556)", () => {
  const methods = { password: true, oidc: false, forgot_password_url: "https://docs.example.test/" };

  it("shows the form in a browser that is signed in, and says who is", async () => {
    signedIn(MEMBER, { "GET /auth/methods": ok(methods) });
    renderWithProviders(<App />, { route: "/reset-password" });

    expect(await screen.findByLabelText("One-time code")).toBeInTheDocument();
    expect(screen.getByLabelText("Email")).toHaveValue("admin@example.test");
    expect(
      screen.getByText(
        "This browser is signed in as admin@example.test; setting a password here signs it in as the account the code is for.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByRole("navigation", { name: "Main" })).not.toBeInTheDocument();
    await waitFor(() => expect(document.title).toBe("Set your password · Purser"));
  });

  it("shows the form when signed out, with nothing about an account", async () => {
    mockApi({
      "GET /auth/setup/status": ok({ setup_needed: false }),
      "GET /auth/me": fail(401, "not signed in"),
      "GET /auth/methods": ok(methods),
    });
    renderWithProviders(<App />, { route: "/reset-password" });

    expect(await screen.findByLabelText("One-time code")).toBeInTheDocument();
    expect(screen.getByLabelText("Email")).toHaveValue("");
    expect(screen.queryByText(/This browser is signed in/)).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Back to sign in" })).toBeInTheDocument();
  });

  it("opens Purser afresh once the password is set", async () => {
    signedIn(MEMBER, {
      "GET /auth/methods": ok(methods),
      "POST /auth/password/reset": ok({ id: "u-2", email: "member@example.test" }),
    });
    // A whole page load: nothing read as the earlier account stays on screen.
    const go = vi.spyOn(afterReset, "go").mockImplementation(() => {});
    const { user } = renderWithProviders(<App />, { route: "/reset-password" });
    const email = await screen.findByLabelText("Email");
    await user.clear(email);
    await user.type(email, "member@example.test");
    await user.type(screen.getByLabelText("One-time code"), "K7QM-2XPA-9TDW-4HRC");
    await user.type(screen.getByLabelText("New password (8+ characters)"), "a-new-passphrase");
    await user.type(screen.getByLabelText("New password again"), "a-new-passphrase");
    await user.click(screen.getByRole("button", { name: "Set password" }));
    await waitFor(() => expect(go).toHaveBeenCalledOnce());
    expect(apiMock.POST).toHaveBeenCalledWith("/auth/password/reset", expect.objectContaining({
      body: expect.objectContaining({ email: "member@example.test" }),
    }));
    go.mockRestore();
  });
});

describe("Settings area (#542)", () => {
  it("shows an admin every section, marks the active one and names the tab", async () => {
    signedIn(ADMIN, { "GET /users": ok([]) });
    renderWithProviders(<App />, { route: "/settings/users" });

    expect(await screen.findByRole("heading", { name: "Add a user" })).toBeInTheDocument();
    const sections = within(settingsNav()).getAllByRole("link").map((l) => l.textContent);
    expect(sections).toEqual([
      "Overview",
      "Connections",
      "Categories",
      "Payees",
      "Tags",
      "Rules",
      "Market data",
      "Agents & API",
      "Your account",
      "General",
      "Users",
      "Security",
      "Audit log",
    ]);
    // Grouped (#827): each group is a list named after it.
    const groupNames = within(settingsNav())
      .getAllByRole("list")
      .slice(1)
      .map((g) => document.getElementById(g.getAttribute("aria-labelledby") ?? "")?.textContent);
    expect(groupNames).toEqual(["Your finances", "Agents", "You", "Administration"]);
    // The sr-only group names stay inside the nav's sideways scroll at phone
    // width (absolutely positioned, they need a positioned nav to hold them).
    expect(settingsNav()).toHaveClass("relative", "overflow-x-auto");
    expect(screen.getByRole("heading", { level: 1, name: "Users" })).toBeInTheDocument();
    expect(within(settingsNav()).getByRole("link", { name: "Users" })).toHaveAttribute(
      "aria-current",
      "page",
    );
    expect(within(mainNav()).getByRole("link", { name: "Settings" })).toHaveAttribute(
      "aria-current",
      "page",
    );
    await waitFor(() => expect(document.title).toBe("Users · Settings · Purser"));
  });

  it("hides the admin-only sections from a member and names the tab", async () => {
    signedIn(MEMBER, { "GET /categories": ok([]) });
    renderWithProviders(<App />, { route: "/settings/categories" });

    await screen.findByRole("navigation", { name: "Settings" });
    expect(await within(settingsNav()).findByRole("link", { name: "Categories" })).toHaveAttribute(
      "aria-current",
      "page",
    );
    const sections = within(settingsNav()).getAllByRole("link").map((l) => l.textContent);
    expect(sections).toEqual([
      "Overview",
      "Connections",
      "Categories",
      "Payees",
      "Tags",
      "Rules",
      "Market data",
      "Agents & API",
      "Your account",
    ]);
    // No empty Administration group (#827).
    expect(within(settingsNav()).getAllByRole("list")).toHaveLength(4);
    expect(within(settingsNav()).queryByText("Administration")).not.toBeInTheDocument();
    await waitFor(() => expect(document.title).toBe("Categories · Settings · Purser"));
  });

  it.each([
    ["an admin", ADMIN],
    ["a member", MEMBER],
  ])("leads %s from the sidebar's email to Change password (#1556)", async (_who, scopes) => {
    signedIn(scopes);
    const { user } = renderWithProviders(<App />, { route: "/selection" });
    await user.click(await within(await screen.findByRole("navigation", { name: "Main" })).findByRole("link", { name: "admin@example.test" }));

    expect(await screen.findByRole("heading", { level: 1, name: "Your account" })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Change password" })).toBeInTheDocument();
    await waitFor(() => expect(document.title).toBe("Your account · Settings · Purser"));
  });

  it("tells a member who reaches an admin-only section directly, without calling it", async () => {
    signedIn(MEMBER);
    renderWithProviders(<App />, { route: "/settings/users" });

    expect(await screen.findByText(/Users is managed by an administrator/)).toBeInTheDocument();
    // GET /users is unrouted: a call would fail this test.
    expect(apiMock.GET).not.toHaveBeenCalledWith("/users");
  });

  it.each([
    ["an admin", ADMIN],
    ["a member", MEMBER],
  ])("opens the overview for %s at /settings (#827)", async (_who, scopes) => {
    signedIn(scopes, {
      "GET /config": ok(configOut()),
      "GET /connections": ok([]),
      "GET /connections/inventory": ok([]),
      "GET /rules": ok([]),
      "GET /prices/status": fail(503, "unavailable"),
      "GET /tokens": ok([]),
      "GET /users": ok([]),
      "GET /audit": ok({ items: [], next_cursor: null }),
    });
    renderWithProviders(
      <>
        <App />
        <Where />
      </>,
      { route: "/settings" },
    );
    expect(await screen.findByRole("heading", { level: 1, name: "Settings" })).toBeInTheDocument();
    expect(screen.getByTestId("where")).toHaveTextContent(/^\/settings$/);
    expect(within(settingsNav()).getByRole("link", { name: "Overview" })).toHaveAttribute(
      "aria-current",
      "page",
    );
    await waitFor(() => expect(document.title).toBe("Settings · Purser"));
    expect(await screen.findByRole("link", { name: /^Connections.*No bank connected/ })).toBeInTheDocument();
    if (scopes === MEMBER) {
      expect(screen.queryByRole("heading", { name: "Administration" })).not.toBeInTheDocument();
      expect(apiMock.GET).not.toHaveBeenCalledWith("/config");
      expect(apiMock.GET).not.toHaveBeenCalledWith("/users");
      expect(apiMock.GET).not.toHaveBeenCalledWith("/audit", expect.anything());
    } else {
      expect(await screen.findByRole("heading", { name: "Administration" })).toBeInTheDocument();
    }
  });
});

describe("Settings, Categories tabs (#694)", () => {
  const tabsNav = () => screen.getByRole("navigation", { name: "Categories" });
  const tabNames = () => within(tabsNav()).getAllByRole("link").map((l) => l.textContent);

  it("opens on the Categories tab, each tab with its own URL", async () => {
    signedIn(ADMIN, { "GET /categories": ok([]), "GET /config": ok(configOut()) });
    renderWithProviders(
      <>
        <App />
        <Where />
      </>,
      { route: "/settings/categories" },
    );

    expect(await screen.findByRole("heading", { name: "Transactions that need review" })).toBeInTheDocument();
    expect(tabNames()).toEqual(["Categories", "AI categorization"]);
    expect(within(tabsNav()).getByRole("link", { name: "Categories" })).toHaveAttribute("aria-current", "page");
    expect(within(tabsNav()).getByRole("link", { name: "AI categorization" })).toHaveAttribute("href", "/settings/categories/ai");
    await waitFor(() => expect(document.title).toBe("Categories · Settings · Purser"));
  });

  it("moves between tabs, keeping Categories current in the section list", async () => {
    signedIn(ADMIN, { "GET /categories": ok([]), "GET /config": ok(configOut()), "GET /rules": ok([]) });
    const { user } = renderWithProviders(
      <>
        <App />
        <Where />
      </>,
      { route: "/settings/categories" },
    );

    await user.click(
      await within(await screen.findByRole("navigation", { name: "Categories" })).findByRole("link", {
        name: "AI categorization",
      }),
    );
    expect(screen.getByTestId("where")).toHaveTextContent("/settings/categories/ai");
    expect(await screen.findByRole("heading", { name: "Minimum confidence" })).toBeInTheDocument();
    expect(screen.getByLabelText("Provider")).toHaveValue("none");
    await waitFor(() => expect(document.title).toBe("AI categorization · Categories · Settings · Purser"));
  });

  it("gives rules a section of their own, a tab per kind, and sends the old tab there (decision 241, #1488)", async () => {
    signedIn(MEMBER, { "GET /categories": ok([]), "GET /rules": ok([]) });
    renderWithProviders(
      <>
        <App />
        <Where />
      </>,
      { route: "/settings/categories/rules" },
    );

    // It opens on Categorize; Rename and Transfers are tabs (#1488, D6).
    expect(await screen.findByRole("heading", { name: "Categorize" })).toBeInTheDocument();
    expect(screen.getByTestId("where")).toHaveTextContent("/settings/rules");
    const tabs = screen.getByRole("navigation", { name: "Rules" });
    await waitFor(() =>
      expect(within(tabs).getAllByRole("link").map((l) => l.textContent)).toEqual([
        "Categorize 0",
        "Rename & tag 0",
        "Transfers 0",
      ]),
    );
    expect(screen.queryByRole("heading", { name: "Transfers" })).not.toBeInTheDocument();
    expect(within(settingsNav()).getByRole("link", { name: "Rules" })).toHaveAttribute("aria-current", "page");
    expect(apiMock.GET).not.toHaveBeenCalledWith("/config");
  });

  it("tells a member who reaches the AI tab directly, without reading the config", async () => {
    signedIn(MEMBER);
    renderWithProviders(<App />, { route: "/settings/categories/ai" });

    expect(await screen.findByText(/AI categorization is managed by an administrator/)).toBeInTheDocument();
    expect(tabNames()).toEqual(["Categories"]);
    // GET /config is unrouted: a call would fail this test.
    expect(apiMock.GET).not.toHaveBeenCalledWith("/config");
  });
});

describe("Settings, Agents & API tabs (#771)", () => {
  const tabsNav = () => screen.getByRole("navigation", { name: "Agents & API" });
  const tabNames = () => within(tabsNav()).getAllByRole("link").map((l) => l.textContent);

  it("opens on the Tokens tab, each tab with its own URL", async () => {
    signedIn(ADMIN, { "GET /tokens": ok([]), "GET /config/network": ok(networkOut()) });
    renderWithProviders(<App />, { route: "/settings/agents" });

    expect(await screen.findByRole("heading", { name: "API tokens" })).toBeInTheDocument();
    expect(tabNames()).toEqual([
      "Tokens",
      "Signed-in devices",
      "Events",
      "Ask me before",
      "Agent Purser UI integration",
    ]);
    expect(within(tabsNav()).getByRole("link", { name: "Ask me before" })).toHaveAttribute(
      "href",
      "/settings/agents/ask-before",
    );
    expect(within(tabsNav()).getByRole("link", { name: "Tokens" })).toHaveAttribute("aria-current", "page");
    expect(within(tabsNav()).getByRole("link", { name: "Signed-in devices" })).toHaveAttribute(
      "href",
      "/settings/agents/devices",
    );
    expect(within(tabsNav()).getByRole("link", { name: "Events" })).toHaveAttribute("href", "/settings/agents/events");
    await waitFor(() => expect(document.title).toBe("Agents & API · Settings · Purser"));
  });

  it("opens the signed-in devices and the events on their own tabs", async () => {
    signedIn(ADMIN, {
      "GET /tokens": ok([]),
      "GET /oauth/grants": ok([]),
      "GET /config": ok(configOut()),
      "GET /config/network": ok(networkOut()),
      "GET /events/subscriptions": ok([]),
    "GET /events/callback-requests": ok([]),
      "GET /webhooks": ok([]),
      "GET /webhooks/event-types": ok([]),
      "GET /connect": ok(connectLinkOut()),
    });
    const { user } = renderWithProviders(<App />, { route: "/settings/agents" });

    await screen.findByRole("heading", { name: "API tokens" });
    await user.click(within(tabsNav()).getByRole("link", { name: "Signed-in devices" }));
    expect(await screen.findByRole("heading", { name: "Signed-in devices" })).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "API tokens" })).not.toBeInTheDocument();
    // The section stays marked in the settings list while a tab is open.
    expect(within(settingsNav()).getByRole("link", { name: "Agents & API" })).toHaveAttribute("aria-current", "page");
    await waitFor(() =>
      expect(document.title).toBe("Signed-in devices · Agents & API · Settings · Purser"),
    );

    await user.click(within(tabsNav()).getByRole("link", { name: "Events" }));
    expect(await screen.findByRole("heading", { name: "Event subscriptions" })).toBeInTheDocument();
    // One introduction above both cards (#1052).
    expect(screen.getByText(/needs nothing\s+set up and is not listed here/)).toBeInTheDocument();
    // The admin's own webhooks share the tab (#1014).
    expect(await screen.findByRole("heading", { name: "Webhooks" })).toBeInTheDocument();

    await user.click(within(tabsNav()).getByRole("link", { name: "Ask me before" }));
    expect(await screen.findByLabelText("Ask me before these changes")).toHaveValue("never");
    await waitFor(() => expect(document.title).toBe("Ask me before · Agents & API · Settings · Purser"));
  });

  it("lets a member open the agent integration tab without admin configuration access", async () => {
    signedIn(MEMBER, { "GET /tokens": ok([]) });
    const { user } = renderWithProviders(<App />, { route: "/settings/agents" });

    const navigation = await screen.findByRole("navigation", { name: "Agents & API" });
    await user.click(within(navigation).getByRole("link", { name: "Agent Purser UI integration" }));
    expect(await screen.findByRole("heading", { name: "Agent Purser UI integration" })).toBeInTheDocument();
    expect(screen.getByRole("switch", { name: "Show agent tools" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Show connect steps" })).toBeEnabled();
    expect(apiMock.GET).not.toHaveBeenCalledWith("/config");
  });

  it.each([
    ["events", "Events"],
    ["ask-before", "Ask me before"],
  ])("shows members their tabs, and says /%s is an administrator's", async (path, label) => {
    signedIn(MEMBER, { "GET /tokens": ok([]) });
    renderWithProviders(<App />, { route: `/settings/agents/${path}` });

    expect(
      await screen.findByText(new RegExp(`${label} is managed by an administrator`)),
    ).toBeInTheDocument();
    expect(tabNames()).toEqual(["Tokens", "Signed-in devices", "Agent Purser UI integration"]);
    // GET /events/subscriptions and GET /config are unrouted: a call would fail this test.
    expect(apiMock.GET).not.toHaveBeenCalledWith("/events/subscriptions");
    expect(apiMock.GET).not.toHaveBeenCalledWith("/config");
  });
});

describe("Agent connection instructions (#1300)", () => {
  it("opens first-run steps on click and leaves them closed on hover", async () => {
    signedIn(ADMIN);
    const { user } = renderWithProviders(<App />, { route: "/selection" });
    const trigger = await screen.findByRole("button", { name: "Connect your AI agent" });
    await user.hover(trigger);
    expect(screen.queryByRole("dialog", { name: "Connect your AI agent" })).not.toBeInTheDocument();
    await user.click(trigger);
    const steps = await screen.findByRole("dialog", { name: "Connect your AI agent" });
    expect(within(steps).getByText(/Connect to the Purser UI at wss:\/\/purser.example.com\/agent-ui\/socket/)).toBeVisible();
  });

  it("shows the configured socket address inline and takes admins to the Tokens tab", async () => {
    signedIn(ADMIN, {
      "GET /agent-requests/summary": ok({
        queued: 0, claimed: 0, answered_unseen: 0,
        agent: { state: "disconnected", name: "Helper", icon_url: null, last_heard_at: null, token_name: null },
      }),
      "GET /config/agent-ui": ok({
        agent_ui_enabled: true, agent_ui_name: "Helper", agent_ui_icon: null, agent_ui_expire_days: 7,
        public_url: "http://purser.example.test:8000",
      }),
      "GET /tokens": ok([]),
      "GET /config/network": ok(networkOut()),
    });
    const { user } = renderWithProviders(<App />, { route: "/selection" });
    await user.hover(await screen.findByRole("button", { name: "Helper not connected" }));
    const card = screen.getByRole("region", { name: "Helper isn’t connected right now." });
    expect(within(card).getByText("ws://purser.example.test:8000/agent-ui/socket")).toBeVisible();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    await user.click(within(card).getByRole("link", { name: "Create a token…" }));
    expect(await screen.findByRole("heading", { name: "API tokens" })).toBeVisible();
    expect(card).not.toBeInTheDocument();
  });
});

describe("Moved routes (#542)", () => {
  // Every page an old link can land on, quiet: lists empty, config defaults.
  const quiet = {
    "GET /config": ok(configOut()),
    "GET /config/network": fail(503, "unavailable"),
    "GET /connections": ok([]),
    "GET /connections/inventory": ok([]),
    "GET /plaid": ok(plaidStatusOut()),
    "GET /categories": ok([]),
    "GET /rules": ok([]),
    "GET /prices/status": fail(503, "unavailable"),
    "GET /prices/symbols": fail(503, "unavailable"),
    "GET /tokens": ok([]),
    "GET /events/subscriptions": ok([]),
    "GET /events/callback-requests": ok([]),
    "GET /users": ok([]),
    "GET /audit/options": fail(503, "unavailable"),
    "GET /audit/activity": fail(503, "unavailable"),
    "GET /audit": fail(503, "unavailable"),
    "GET /accounts": ok([]),
    "GET /networth": ok({ net_worth: "0.00", assets: "0.00", liabilities: "0.00" }),
    "GET /networth/potential": fail(503, "unavailable"),
    "GET /networth/history": ok({
      range: "all", start: "2026-11-17", end: "2026-11-17", interval_days: 0, history_start: null,
      ranges: [], points: [], current: "0", change: "0", change_pct: null,
    }),
    "GET /spending/summary": fail(503, "unavailable"),
    "GET /budgets": ok([]),
    "GET /suggestions/counts": fail(503, "unavailable"),
    "GET /matching/unmatched": fail(503, "unavailable"),
    "GET /matching/auto-confirmed": fail(503, "unavailable"),
    "GET /suggestions/attached-automatically": fail(503, "unavailable"),
    "GET /transactions/review-summary": fail(503, "unavailable"),
    "GET /transactions": ok({ items: [], total: 0, limit: 50, offset: 0 }),
  };

  it.each([
    // /settings opens the overview (#827).
    ["/config", "/settings"],
    ["/config/simplefin", "/settings/connections"],
    ["/config/categories", "/settings/categories"],
    ["/config/rules", "/settings/rules"],
    ["/settings/categories/rules", "/settings/rules"],
    ["/settings/categories/rules?from=bookmark", "/settings/rules?from=bookmark"],
    ["/config/prices", "/settings/market-data"],
    ["/settings/prices", "/settings/market-data"],
    ["/config/settings", "/settings/general"],
    ["/settings/advanced", "/settings/general"],
    ["/connections", "/settings/connections"],
    ["/tokens", "/settings/agents"],
    ["/users", "/settings/users"],
    ["/audit?view=technical&outcome=legacy", "/settings/audit?view=technical&outcome=legacy"],
    ["/review", "/"],
    ["/search", "/transactions"],
    ["/search?q=coffee", "/transactions?q=coffee"],
  ])("sends %s to %s", async (from, to) => {
    signedIn(ADMIN, quiet);
    renderWithProviders(
      <>
        <App />
        <Where />
      </>,
      { route: from },
    );
    await waitFor(() => expect(screen.getByTestId("where").textContent).toBe(to));
  });

  it("lands the old /search?q= address on Transactions with its query (#825)", async () => {
    signedIn(MEMBER, {
      "GET /transactions": ok({ items: [], total: 0, limit: 50, offset: 0 }),
      "GET /categories": ok([]),
    });
    renderWithProviders(
      <>
        <App />
        <Where />
      </>,
      { route: "/search?q=coffee+shop" },
    );
    expect(await screen.findByLabelText("Search transactions")).toHaveValue("coffee shop");
    expect(screen.getByRole("heading", { name: "Transactions" })).toBeInTheDocument();
    expect(screen.getByTestId("where").textContent).toBe("/transactions?q=coffee+shop");
  });

  it("keeps agent links to /selection and register links where they are", async () => {
    signedIn(MEMBER, { "GET /transactions/selection": ok([]) });
    renderWithProviders(
      <>
        <App />
        <Where />
      </>,
      { route: "/selection?id=t-1&note=two+largest" },
    );
    await waitFor(() => expect(document.title).toBe("Selected transactions · Purser"));
    expect(screen.getByTestId("where").textContent).toBe("/selection?id=t-1&note=two+largest");
  });
});
