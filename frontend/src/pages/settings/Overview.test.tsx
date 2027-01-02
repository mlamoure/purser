import { screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { components } from "../../api/schema";
import { apiMock, fail, mockApi, ok } from "../../test/api";
import { meQuery } from "../../lib/me";
import { categorizeStatus, configOut, ruleOut } from "../../test/fixtures";
import { renderWithProviders } from "../../test/render";
import SettingsOverview from "./Overview";

type Schemas = components["schemas"];

const NOW = new Date("2026-11-17T12:00:00Z");
const ago = (minutes: number) => new Date(NOW.getTime() - minutes * 60_000).toISOString();

const connection = (over: Partial<Schemas["HealthOut"]> = {}): Schemas["HealthOut"] => ({
  id: "conn-1",
  provider: "simplefin",
  status: "active",
  created_at: "2026-06-01T12:00:00Z",
  last_fetch_at: ago(120),
  last_errors: [],
  last_issues: [],
  protocol_version: 2,
  fetches_today: 1,
  backfill_cursor: null,
  backfill_complete: true,
  supports_refetch: true,
  one_login: false,
  ...over,
});

const feedAccount = (
  over: Partial<Schemas["InventoryAccountOut"]> = {},
): Schemas["InventoryAccountOut"] => ({
  external_id: "ext-1",
  name: "Synthetic Checking",
  account: "assets.checking",
  connected: true,
  ambiguous: false,
  closed: false,
  ignored: false,
  stale: false,
  balance_date: null,
  days_since_balance: 0,
  holdings: 0,
  transactions: 10,
  issue: null,
  unvested: false,
  ...over,
});

const inventory = (
  accounts: Schemas["InventoryAccountOut"][],
  issue: Schemas["InventoryLoginOut"]["issue"] = null,
): Schemas["InventoryConnectionOut"][] => [
  {
    connection_id: "conn-1",
    provider: "simplefin",
    last_sync_at: ago(120),
    protocol_version: 2,
    stale_days: 4,
    status: "active",
    logins: [
      { conn_id: "login-1", institution: "Example Bank", url: null, issue, other_accounts: 0, accounts },
    ],
  },
];

const token = (over: Partial<Schemas["TokenOut"]> = {}): Schemas["TokenOut"] => ({
  id: "t-1",
  name: "my-agent",
  kind: "api",
  scopes: ["read", "write"],
  created_at: "2026-10-01T12:00:00Z",
  expires_at: null,
  last_used_at: null,
  integration_id: null,
  is_current: false,
  ...over,
});

const user = (id: string): Schemas["UserOut"] => ({
  id,
  email: `${id}@example.test`,
  display_name: null,
  role: "member",
  has_password: true,
  has_oidc: false,
  oidc_issuer: null,
  password_reset_expires_at: null,
  created_at: "2026-01-05T12:00:00Z",
});

/** What every row reads for a member (read + write scopes). */
const MEMBER_ROUTES = {
  "GET /connections": ok([connection()]),
  "GET /connections/inventory": ok(
    inventory([
      feedAccount(),
      feedAccount({ external_id: "ext-2", account: "liabilities.card" }),
      feedAccount({ external_id: "ext-3", account: "assets.savings" }),
      feedAccount({ external_id: "ext-4", account: "assets.brokerage" }),
    ]),
  ),
  "GET /rules": ok([
    ruleOut({ id: "r-1", state: "active" }),
    ruleOut({ id: "r-2", state: "active" }),
    ruleOut({ id: "r-3", state: "draft" }),
    ruleOut({ id: "r-4", state: "disabled" }),
  ]),
  "GET /categorize/status": ok(categorizeStatus({ configured: false })),
  "GET /prices/status": ok({
    provider: "none",
    fallback_provider: "none",
    stale_days: 7,
    last_failure: null,
    last_fetched_at: null,
    last_run_at: null,
    next_run_at: null,
    symbols: [
      { symbol: "IDXF", close: "101.2500", price_as_of: "2026-11-17", source: "manual", stale: false },
      { symbol: "BNDF", close: "48.1000", price_as_of: "2026-11-17", source: "manual", stale: false },
    ],
  }),
  "GET /tokens": ok([
    token({ last_used_at: ago(14) }),
    token({ id: "t-2", name: "other-agent", last_used_at: ago(600) }),
    token({ id: "s-1", kind: "session", name: "session:password", last_used_at: ago(1), is_current: true }),
  ]),
};

/** What the admin rows read on top. */
const ADMIN_ROUTES = {
  "GET /config": ok(configOut({ timezone: "America/New_York", session_ttl_days: 30 })),
  "GET /users": ok([user("u-1"), user("u-2")]),
  "GET /audit": ok({ items: [{ at: ago(120), id: "a-1" }], next_cursor: null }),
};

function renderAs(scopes: string[]) {
  const view = renderWithProviders(<SettingsOverview />, { route: "/settings" });
  view.queryClient.setQueryData(meQuery.queryKey, { scopes } as never);
  return view;
}

const row = (name: string) => screen.getByRole("link", { name: new RegExp(`^${name}`) });

beforeEach(() => {
  vi.useFakeTimers({ now: NOW, toFake: ["Date"] });
});
afterEach(() => {
  vi.useRealTimers();
});

describe("Settings overview (#827)", () => {
  it("shows an admin every group and each row's state", async () => {
    mockApi({ ...MEMBER_ROUTES, ...ADMIN_ROUTES });
    renderAs(["read", "write", "admin"]);

    expect(await screen.findByRole("heading", { level: 2, name: "Administration" })).toBeInTheDocument();
    const groups = screen.getAllByRole("heading", { level: 2 });
    expect(groups.map((h) => h.textContent)).toEqual(["Your finances", "Agents", "You", "Administration"]);
    expect(screen.getByText("Only administrators see these.")).toBeInTheDocument();

    await waitFor(() =>
      expect(row("Connections")).toHaveTextContent(
        "1 bank connection with 4 accounts. Purser checks it every day at 6:30 AM.",
      ),
    );
    expect(row("Connections")).toHaveTextContent("Synced 2 hours ago");
    expect(row("Connections")).toHaveAttribute("href", "/settings/connections");
    await waitFor(() => expect(row("Categories")).toHaveTextContent("AI off"));
    await waitFor(() => expect(row("Rules")).toHaveTextContent("2 rules · 1 draft to review"));
    await waitFor(() => expect(row("Market data")).toHaveTextContent("2 symbols, prices current"));
    // The browser session is not an API token.
    await waitFor(() => expect(row("Agents & API")).toHaveTextContent("2 tokens · last used 14 minutes ago"));
    await waitFor(() => expect(row("General")).toHaveTextContent("America/New_York"));
    await waitFor(() => expect(row("Users")).toHaveTextContent("2 users"));
    expect(row("Security")).toHaveTextContent("Password sign-in · 30-day sessions");
    await waitFor(() => expect(row("Audit log")).toHaveTextContent("Last change 2 hours ago"));
    expect(screen.queryByRole("link", { name: /Advanced/ })).not.toBeInTheDocument();
    expect(apiMock.GET).toHaveBeenCalledWith("/audit", { params: { query: { kind: "change", limit: 1 } } });
  });

  it("shows a member only their groups and makes no admin-scoped call", async () => {
    // /config, /users and /audit are unrouted: a call would fail the test.
    mockApi(MEMBER_ROUTES);
    renderAs(["read", "write"]);

    await waitFor(() => expect(row("Agents & API")).toHaveTextContent("2 tokens"));
    const groups = screen.getAllByRole("heading", { level: 2 });
    expect(groups.map((h) => h.textContent)).toEqual(["Your finances", "Agents", "You"]);
    expect(screen.queryByText("Only administrators see these.")).not.toBeInTheDocument();
    expect(screen.getAllByRole("link").map((l) => l.getAttribute("href"))).toEqual([
      "/settings/connections",
      "/settings/categories",
      "/settings/payees",
      "/settings/tags",
      "/settings/rules",
      "/settings/market-data",
      "/settings/agents",
      "/settings/account",
      "https://github.com/sponsors/mlamoure",
    ]);
    const sponsor = screen.getByRole("link", { name: "Support Purser on GitHub" });
    expect(sponsor).toHaveAttribute("target", "_blank");
    expect(sponsor).toHaveAttribute("rel", "noopener noreferrer");
    // Without the schedule (it lives in GET /config) the counts still show.
    await waitFor(() =>
      expect(row("Connections")).toHaveTextContent("1 bank connection with 4 accounts."),
    );
    expect(row("Connections")).not.toHaveTextContent("checks");
    for (const path of ["/config", "/users", "/audit"]) {
      expect(apiMock.GET).not.toHaveBeenCalledWith(path, expect.anything());
      expect(apiMock.GET).not.toHaveBeenCalledWith(path);
    }
  });

  it("leaves a row without a state when it fails to load, and the rest still show", async () => {
    mockApi({
      ...MEMBER_ROUTES,
      ...ADMIN_ROUTES,
      "GET /users": fail(500, "database unavailable"),
      "GET /prices/status": fail(503, "price provider down"),
    });
    renderAs(["read", "write", "admin"]);

    await waitFor(() => expect(row("General")).toHaveTextContent("America/New_York"));
    await waitFor(() => expect(row("Agents & API")).toHaveTextContent("2 tokens"));
    await waitFor(() => expect(apiMock.GET).toHaveBeenCalledWith("/users"));
    expect(row("Users")).toHaveTextContent(/^UsersWho can sign in, and whether they are an administrator or a member\.$/);
    expect(row("Market data")).toHaveTextContent(
      /^Market dataWhere share prices come from, and how old a price may be before it counts as stale\.$/,
    );
    expect(screen.queryByText(/database unavailable|price provider down/)).not.toBeInTheDocument();
  });

  it("leads Connections with the problem the Connections page shows", async () => {
    mockApi({
      ...MEMBER_ROUTES,
      "GET /connections/inventory": ok(
        inventory(
          [feedAccount(), feedAccount({ external_id: "ext-2", account: null })],
          { code: "con.auth", message: "The bank wants you to sign in again." },
        ),
      ),
    });
    renderAs(["read", "write"]);

    await waitFor(() => expect(row("Connections")).toHaveTextContent("1 bank needs a new login"));
    expect(row("Connections")).not.toHaveTextContent("Synced");
  });

  it("leads Connections with a refusal of Purser's access (#1098)", async () => {
    const refused = "SimpleFIN Bridge refused Purser's access: renew Purser's access at SimpleFIN Bridge";
    mockApi({
      ...MEMBER_ROUTES,
      "GET /connections/inventory": ok([{ ...inventory([feedAccount()])[0], access_refused: refused }]),
    });
    renderAs(["read", "write"]);

    await waitFor(() => expect(row("Connections")).toHaveTextContent(refused));
    expect(row("Connections")).not.toHaveTextContent("Synced");
  });

  it.each([
    [[connection({ status: "disabled" })], "No bank connected"],
    [[connection({ last_fetch_at: null })], "Not synced yet"],
  ])("says when nothing syncs", async (connections, words) => {
    mockApi({ ...MEMBER_ROUTES, "GET /connections": ok(connections) });
    renderAs(["read", "write"]);
    await waitFor(() => expect(row("Connections")).toHaveTextContent(words));
  });

  it("counts the disabled users beside the rest", async () => {
    mockApi({
      ...MEMBER_ROUTES,
      ...ADMIN_ROUTES,
      "GET /users": ok([user("u-1"), user("u-2"), { ...user("u-3"), disabled_at: "2026-12-27T15:00:00Z" }]),
    });
    renderAs(["read", "write", "admin"]);
    await waitFor(() => expect(row("Users")).toHaveTextContent("3 users · 1 disabled"));
  });

  it("counts stale prices and unused tokens", async () => {
    mockApi({
      ...MEMBER_ROUTES,
      "GET /prices/status": ok({
        provider: "none",
        fallback_provider: "none",
        stale_days: 7,
        last_failure: null,
        last_fetched_at: null,
        last_run_at: null,
        next_run_at: null,
        symbols: [
          { symbol: "IDXF", close: "101.2500", price_as_of: "2026-11-01", source: "manual", stale: true },
          { symbol: "BNDF", close: "48.1000", price_as_of: "2026-11-17", source: "manual", stale: false },
        ],
      }),
      "GET /tokens": ok([token()]),
    });
    renderAs(["read", "write"]);
    await waitFor(() => expect(row("Market data")).toHaveTextContent("1 of 2 prices stale"));
    await waitFor(() => expect(row("Agents & API")).toHaveTextContent("1 token · never used"));
    expect(within(row("Market data")).getByText("1 of 2 prices stale")).toHaveClass("text-warning");
  });
});
