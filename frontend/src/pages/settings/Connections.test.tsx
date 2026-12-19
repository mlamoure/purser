import { screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { components } from "../../api/schema";
import { apiMock, fail, mockApi, ok } from "../../test/api";
import { meQuery } from "../../lib/me";
import { accountOut, configOut, plaidStatusOut } from "../../test/fixtures";
import { renderWithProviders } from "../../test/render";
import { fields } from "../../test/fields";
import { hoverTip } from "../../test/tooltip";
import Connections from "./Connections";

type DiscoveredOut = components["schemas"]["DiscoveredOut"];

const CONNECTION = {
  id: "conn-1",
  provider: "simplefin",
  status: "active",
  created_at: "2026-06-01T12:00:00Z",
  last_fetch_at: "2026-06-02T12:00:00Z",
  last_errors: [],
  last_issues: [],
  protocol_version: 2,
  fetches_today: 1,
  backfill_cursor: null,
  backfill_complete: true,
};

function row(over: Partial<DiscoveredOut>): DiscoveredOut {
  return {
    external_id: "ext-card",
    name: "Synthetic Card",
    org: "Example Bank",
    currency: "USD",
    balance: "-535.00",
    balance_date: null,
    mapped_account_id: "acct-card",
    mapped_account_path: "liabilities.card",
    mapped_account_name: "Example Card",
    ledger_balance: "-523.0000",
    drift: "-12.0000",
    drift_basis: "pending_inclusive",
    drift_basis_pinned: false,
    drift_basis_learned: "pending_inclusive",
    ambiguous: false,
    ignored: false,
    ...over,
  };
}

function setup(rows: DiscoveredOut[], connection: object = CONNECTION) {
  mockApi({
      "GET /accounts": ok([]),
    "GET /connections": ok([connection]),
    "GET /config": ok(undefined),
    "GET /connections/{connection_id}/discovered": ok(rows),
    "GET /connections/inventory": ok([]),
      "GET /plaid": ok(plaidStatusOut()),
    "PATCH /accounts/{account_id}": ok({}),
  });
  return renderAs(["read", "write", "admin"]);
}

function renderAs(scopes: string[]) {
  const view = renderWithProviders(<Connections />);
  view.queryClient.setQueryData(meQuery.queryKey, { scopes } as never);
  return view;
}

describe("SimpleFin feed accounts: drift-basis pin (issue #307)", () => {
  it("marks a pinned basis and shows the learned one under Auto", async () => {
    setup([
      row({
        drift_basis: "pending_inclusive",
        drift_basis_pinned: true,
        drift_basis_learned: "posted_only",
      }),
      row({
        external_id: "ext-loan",
        name: "Synthetic Loan",
        mapped_account_id: "acct-loan",
        mapped_account_path: "liabilities.loan",
        mapped_account_name: "Example Loan",
        ledger_balance: null,
        drift: null,
        drift_basis: null,
        drift_basis_learned: null,
      }),
    ]);
    const select = await screen.findByRole("combobox", {
      name: "Drift basis for Example Card",
    });
    expect(select).toHaveValue("pending_inclusive");
    expect(within(select).getByRole("option", { name: "Auto (learned: posted only)" })).toBeInTheDocument();
    expect(screen.getByText("pinned")).toBeInTheDocument();
    // The drift check never runs on the loan: no basis control for it.
    expect(
      screen.queryByRole("combobox", { name: "Drift basis for Example Loan" }),
    ).not.toBeInTheDocument();
  });

  it("pins a basis through PATCH /accounts", async () => {
    const { user } = setup([row({ drift_basis_learned: "pending_inclusive" })]);
    const select = await screen.findByRole("combobox", {
      name: "Drift basis for Example Card",
    });
    expect(select).toHaveValue("auto");
    expect(screen.queryByText("pinned")).not.toBeInTheDocument();

    await user.selectOptions(select, "posted_only");
    expect(apiMock.PATCH).toHaveBeenCalledWith("/accounts/{account_id}", {
      params: { path: { account_id: "acct-card" } },
      body: { drift_basis_override: "posted_only" },
    });
  });

  it("clears a pin by sending null", async () => {
    const { user } = setup([
      row({ drift_basis: "posted_only", drift_basis_pinned: true, drift_basis_learned: "posted_only" }),
    ]);
    const select = await screen.findByRole("combobox", {
      name: "Drift basis for Example Card",
    });
    expect(select).toHaveValue("posted_only");

    await user.selectOptions(select, "auto");
    expect(apiMock.PATCH).toHaveBeenCalledWith("/accounts/{account_id}", {
      params: { path: { account_id: "acct-card" } },
      body: { drift_basis_override: null },
    });
  });
});

describe("SimpleFin connection errors (issue #479)", () => {
  it("shows each v2 error with its code", async () => {
    setup([], {
      ...CONNECTION,
      status: "warning",
      last_errors: ["Log in again", "Requested range too long"],
      last_issues: [
        { code: "con.auth", msg: "Log in again", conn_id: "CON-1", account_id: null },
        { code: "gen.api", msg: "Requested range too long", conn_id: null, account_id: null },
      ],
    });
    // No bank row carries them here, so both are listed in full.
    expect(await screen.findByText("con.auth: Log in again")).toBeInTheDocument();
    expect(screen.getByText("gen.api: Requested range too long")).toBeInTheDocument();
  });

  it("shows a v1 message without a code", async () => {
    setup([], {
      ...CONNECTION,
      status: "warning",
      last_errors: ["Connection to Example Bank may need attention"],
      last_issues: [
        {
          code: "gen.",
          msg: "Connection to Example Bank may need attention",
          conn_id: null,
          account_id: null,
        },
      ],
      protocol_version: 1,
    });
    expect(
      await screen.findByText("Connection to Example Bank may need attention"),
    ).toBeInTheDocument();
  });
});

describe("SimpleFin feed accounts: map after setup (#539)", () => {
  const unmapped = row({
    external_id: "ext-new",
    name: "New Savings",
    balance: "300.00",
    mapped_account_id: null,
    mapped_account_path: null,
    ledger_balance: null,
    drift: null,
    drift_basis: null,
    drift_basis_learned: null,
  });

  function setupMapping(admin: boolean) {
    let mapped = false;
    mockApi({
      "GET /connections": ok([CONNECTION]),
      "GET /config": ok(undefined),
      "GET /connections/{connection_id}/discovered": () =>
        ok([
          mapped
            ? {
                ...unmapped,
                mapped_account_id: "acct-new",
                mapped_account_path: "assets.new_savings",
                mapped_account_name: "New Savings",
              }
            : unmapped,
        ]),
      "GET /connections/inventory": ok([]),
      "GET /plaid": ok(plaidStatusOut()),
      "GET /accounts": ok([]),
      "POST /connections/{connection_id}/map": () => {
        mapped = true;
        return ok({ account_id: "acct-new", path: "assets.new_savings" });
      },
    });
    return renderAs(admin ? ["read", "write", "admin"] : ["read", "write"]);
  }

  it("maps an unmapped account to a new account and refreshes the list", async () => {
    const { user } = setupMapping(true);
    const tr = (await screen.findByText("New Savings")).closest("tr")!;
    expect(within(tr).getByText("not in Purser yet")).toBeInTheDocument();

    await user.click(within(tr).getByRole("button", { name: "Map New Savings" }));
    await user.selectOptions(screen.getByLabelText("Account type"), "savings");
    await user.click(screen.getByRole("button", { name: "Map account" }));

    expect(apiMock.POST).toHaveBeenCalledWith("/connections/{connection_id}/map", {
      params: { path: { connection_id: "conn-1" } },
      body: {
        external_id: "ext-new",
        create: { name: "New Savings", type: "savings", path: "assets.new_savings", currency: "USD" },
        starting_balance: true,
      },
    });
    // The list refetches and shows the mapping, the Purser account by its
    // name (#552) beside the bank's; the form is gone.
    await waitFor(() => expect(within(tr).getAllByText("New Savings")).toHaveLength(2));
    expect(screen.queryByText("assets.new_savings")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Map account" })).not.toBeInTheDocument();
    const discoveredCalls = apiMock.GET.mock.calls.filter(
      ([path]) => path === "/connections/{connection_id}/discovered",
    );
    expect(discoveredCalls.length).toBeGreaterThanOrEqual(2);
  });

  it("shows the server's reason when mapping fails", async () => {
    const { user } = setupMapping(true);
    mockApi({
      "GET /accounts": ok([]),
      "POST /connections/{connection_id}/map": fail(422, "account path 'assets.new_savings' already exists"),
    });
    await user.click(await screen.findByRole("button", { name: "Map New Savings" }));
    await user.click(screen.getByRole("button", { name: "Map account" }));

    expect(
      await screen.findByText("account path 'assets.new_savings' already exists"),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Map account" })).toBeInTheDocument();
  });

  it("explains Map and Ignore while an account is waiting", async () => {
    setupMapping(true);
    expect(await screen.findByText(/One bank account is not in Purser yet/)).toBeInTheDocument();
    expect(screen.queryByText(/REST API/)).not.toBeInTheDocument();
  });
});

describe("SimpleFin feed accounts: ignore (#560)", () => {
  const mapped = row({ name: "Joint Brokerage", external_id: "ext-a", drift: null });
  const twin = row({
    name: "Joint Brokerage",
    external_id: "ext-b",
    mapped_account_id: null,
    mapped_account_path: null,
    ledger_balance: null,
    drift: null,
    drift_basis: null,
  });

  it("lists a waiting account first, flags a likely duplicate and ignores it", async () => {
    const { user } = setup([mapped, twin]);
    let ignored = false;
    mockApi({
      "GET /accounts": ok([]),
      "GET /connections/{connection_id}/discovered": () =>
        ok([mapped, { ...twin, ignored }]),
      "POST /connections/{connection_id}/ignore": () => {
        ignored = true;
        return ok({ external_id: "ext-b", ignored: true });
      },
    });
    await screen.findByText(/Looks like a duplicate of Example Card,/);
    const rows = screen.getAllByRole("row").filter((r) => within(r).queryByText(/Joint Brokerage/));
    expect(within(rows[0]).getByText("not in Purser yet")).toBeInTheDocument(); // waiting first

    await user.click(screen.getByRole("button", { name: "Ignore Joint Brokerage" }));
    expect(apiMock.POST).toHaveBeenCalledWith("/connections/{connection_id}/ignore", {
      params: { path: { connection_id: "conn-1" } },
      body: { external_id: "ext-b", ignored: true },
    });
    expect(await screen.findByText("ignored")).toBeInTheDocument();
    expect(screen.queryByText(/not in Purser yet/)).not.toBeInTheDocument();
    expect(screen.queryByText(/Looks like a duplicate/)).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Track Joint Brokerage again" })).toBeInTheDocument();
  });

  it("opens the Map form of the account a ?map= link names", async () => {
    mockApi({
      "GET /connections": ok([CONNECTION]),
      "GET /config": ok(undefined),
      "GET /connections/{connection_id}/discovered": ok([mapped, twin]),
      "GET /connections/inventory": ok([]),
      "GET /plaid": ok(plaidStatusOut()),
      "GET /accounts": ok([]),
    });
    const view = renderWithProviders(<Connections />, { route: "/?map=ext-b" });
    view.queryClient.setQueryData(meQuery.queryKey, { scopes: ["read", "write", "admin"] } as never);
    expect(await screen.findByRole("form", { name: "Map Joint Brokerage" })).toBeInTheDocument();
  });
});

describe("Connections for a member session (#547, #542)", () => {
  it("syncs and shows bank health without calling the admin-only endpoints", async () => {
    mockApi({
      "GET /accounts": ok([]),
      "GET /connections": ok([CONNECTION]),
      "GET /connections/inventory": ok([]),
    });
    renderAs(["read", "write"]);

    expect(await screen.findByRole("button", { name: "Sync now" })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Re-fetch a date range" })).toBeInTheDocument();
    expect(screen.queryByText("Compared with Purser")).not.toBeInTheDocument();
    expect(screen.queryByText("Add a SimpleFIN connection")).not.toBeInTheDocument();
    expect(screen.queryByText("Sync schedule")).not.toBeInTheDocument();
    // GET /config and /discovered are admin-scoped: an unrouted call would
    // fail this test, and none was made.
    const paths = apiMock.GET.mock.calls.map(([path]) => path);
    expect(paths).not.toContain("/config");
    expect(paths).not.toContain("/connections/{connection_id}/discovered");
    // Plaid is admin-only (#688): no card, no GET /plaid.
    expect(paths).not.toContain("/plaid");
    expect(screen.queryByRole("region", { name: "Plaid" })).not.toBeInTheDocument();
    // A member cannot read /config, so Plaid reads as coming soon.
    expect(screen.getByRole("region", { name: "Plaid, coming soon" })).toBeInTheDocument();
  });
});

/** Every GET/POST/PUT/DELETE path the page called. */
const calledPaths = () =>
  [apiMock.GET, apiMock.POST, apiMock.PUT, apiMock.DELETE].flatMap((m) => m.mock.calls.map(([path]) => String(path)));

/** A greyed provider offers nothing to click or tab to. */
function expectNothingToUse(region: HTMLElement) {
  expect(region.querySelectorAll("a, button, input, select, textarea, [tabindex]")).toHaveLength(0);
}

describe("Connections lists bank-data providers (decision 218)", () => {
  it("shows Plaid as coming soon while the server has it off, and calls no /plaid route", async () => {
    mockApi({
      "GET /accounts": ok([]),
      "GET /connections": ok([CONNECTION]),
      "GET /config": ok(configOut()),
      "GET /connections/{connection_id}/discovered": ok([row({})]),
      "GET /connections/inventory": ok([]),
    });
    renderAs(["read", "write", "admin"]);

    expect(await screen.findByText("Sync schedule")).toBeInTheDocument();
    expect((await screen.findAllByText("Example Card")).length).toBeGreaterThan(0);
    // SimpleFIN is the offered provider: its name, what it is, its connection.
    expect(screen.getByRole("heading", { level: 2, name: "SimpleFIN" })).toBeInTheDocument();
    expect(screen.getByText(/subscription you pay SimpleFIN for/)).toBeInTheDocument();
    expect(screen.getByRole("region", { name: "SimpleFIN connection" })).toBeInTheDocument();

    const plaid = screen.getByRole("region", { name: "Plaid, coming soon" });
    expect(within(plaid).getByText("Coming soon")).toBeInTheDocument();
    expect(
      within(plaid).getByText("Will link banks, cards and brokerages through your own Plaid account, billed by Plaid."),
    ).toBeInTheDocument();
    expectNothingToUse(plaid);
    expect(screen.queryByRole("region", { name: "Plaid" })).not.toBeInTheDocument();
    expect(calledPaths().filter((path) => path.startsWith("/plaid"))).toEqual([]);
  });

  it("offers a first SimpleFIN connection beside the coming-soon Plaid", async () => {
    mockApi({
      "GET /accounts": ok([]),
      "GET /connections": ok([]),
      "GET /config": ok(configOut()),
      "GET /connections/inventory": ok([]),
    });
    renderAs(["read", "write", "admin"]);

    expect(await screen.findByRole("heading", { level: 3, name: "Add a SimpleFIN connection" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Connect" })).toBeDisabled();
    expectNothingToUse(screen.getByRole("region", { name: "Plaid, coming soon" }));
    expect(calledPaths().filter((path) => path.startsWith("/plaid"))).toEqual([]);
  });

  it("shows today's Plaid management, and no coming soon, when the server has Plaid on", async () => {
    mockApi({
      "GET /accounts": ok([]),
      "GET /connections": ok([CONNECTION]),
      "GET /config": ok(configOut({}, { plaid_enabled: true })),
      "GET /connections/{connection_id}/discovered": ok([row({})]),
      "GET /connections/inventory": ok([]),
      "GET /plaid": ok(plaidStatusOut()),
    });
    renderAs(["read", "write", "admin"]);

    const plaid = await screen.findByRole("region", { name: "Plaid" });
    expect(within(plaid).getByText(/Bring your own Plaid keys/)).toBeInTheDocument();
    expect(screen.getByRole("heading", { level: 2, name: "Plaid" })).toBeInTheDocument();
    expect(screen.getByText(/through your own Plaid account and keys/)).toBeInTheDocument();
    expect(screen.queryByText("Coming soon")).not.toBeInTheDocument();
    expect(screen.queryByText(/Will link banks, cards and brokerages/)).not.toBeInTheDocument();
    // Card titles sit one level below their provider's name.
    expect(screen.getByRole("heading", { level: 3, name: "Connection" })).toBeInTheDocument();
    expect(screen.getByRole("heading", { level: 3, name: "Keys and links" })).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Plaid, coming soon" })).not.toBeInTheDocument();
    expect(apiMock.GET).toHaveBeenCalledWith("/plaid");
  });
});

describe("Connections: the daily sync time is a household clock time (#556)", () => {
  function setupSchedule(timezone: string, hour: number, minute = 30) {
    const config = configOut({ sync_schedule: { preset: "daily", hour, minute }, timezone });
    mockApi({
      "GET /accounts": ok([]),
      "GET /connections": ok([]),
      "GET /connections/inventory": ok([]),
      "GET /plaid": ok(plaidStatusOut()),
      "GET /config": ok(config),
      "PUT /config": ok(config),
    });
    return renderAs(["read", "write", "admin"]);
  }

  async function saveTime(user: ReturnType<typeof setupSchedule>["user"], time: string) {
    const input = await screen.findByLabelText(/^Time \(/);
    await user.clear(input);
    await user.type(input, time);
    const card = screen.getByRole("heading", { name: "Sync schedule" }).closest("div")!;
    await user.click(within(card).getByRole("button", { name: "Save" }));
  }

  it("shows and saves the stored time as is, labelled with the household zone", async () => {
    const { user } = setupSchedule("America/New_York", 6);
    expect(await screen.findByLabelText("Time (America/New_York)")).toHaveValue("06:30");
    expect(screen.getByText(/stays the same on the clock/)).toBeInTheDocument();
    expect(screen.queryByText(/UTC/)).not.toBeInTheDocument();

    await saveTime(user, "07:15");
    await waitFor(() =>
      expect(apiMock.PUT).toHaveBeenCalledWith("/config", {
        body: { sync_schedule: { preset: "daily", hour: 7, minute: 15 }, feed_stale_days: 4 },
      }),
    );
  });

  it("needs no daylight-saving note when the household zone is UTC", async () => {
    const { user } = setupSchedule("UTC", 6);
    expect(await screen.findByLabelText("Time (UTC)")).toHaveValue("06:30");
    expect(screen.queryByText(/stays the same on the clock/)).not.toBeInTheDocument();
    await saveTime(user, "05:00");
    await waitFor(() =>
      expect(apiMock.PUT).toHaveBeenCalledWith("/config", {
        body: { sync_schedule: { preset: "daily", hour: 5, minute: 0 }, feed_stale_days: 4 },
      }),
    );
  });
});

describe("A Plaid connection (#688)", () => {
  const PLAID = {
    ...CONNECTION,
    id: "33333333-3333-4333-8333-333333333333",
    provider: "plaid",
    supports_refetch: false,
    status: "warning",
    fetches_today: 5,
    last_errors: ["Sign in again", "Example Brokerage needs an update"],
    last_issues: [
      { code: "con.auth", msg: "Sign in again", conn_id: "item-1", account_id: null },
      { code: "gen.api", msg: "Example Brokerage needs an update", conn_id: null, account_id: null },
    ],
  };
  const inventory = (action: "repair" | "link_again") => [
    {
      connection_id: PLAID.id,
      provider: "plaid",
      status: "warning",
      last_sync_at: "2026-06-02T12:00:00Z",
      protocol_version: null,
      stale_days: 4,
      logins: [
        {
          institution: "Example Brokerage",
          conn_id: "item-1",
          issue: { code: action === "repair" ? "con.auth" : "con.removed", message: "Sign in again" },
          action,
          other_accounts: 1,
          accounts: [
            {
              name: "Example Brokerage IRA",
              account: "assets.ira",
              external_id: "ext-ira",
              connected: true,
              balance_date: "2026-06-02",
              days_since_balance: 0,
              stale: false,
              holdings: 3,
              transactions: 4,
              cash_difference: "12.5000",
            },
            {
              name: "Example Brokerage 401k",
              account: "assets.retirement",
              external_id: "ext-401k",
              connected: true,
              balance_date: "2026-06-02",
              days_since_balance: 0,
              stale: false,
              holdings: 2,
              transactions: 0,
              unvested: true,
            },
          ],
        },
      ],
    },
  ];

  function setupPlaid(action: "repair" | "link_again") {
    mockApi({
      "GET /accounts": ok([]),
      "GET /connections": ok([PLAID]),
      // Plaid ships switched off (#1030); these tests run with it on.
      "GET /config": ok(configOut({}, { plaid_enabled: true })),
      "GET /connections/{connection_id}/discovered": ok([]),
      "GET /connections/inventory": ok(inventory(action)),
      "GET /plaid": ok(plaidStatusOut()),
      "POST /plaid/links": ok(
        {
          id: "44444444-4444-4444-8444-444444444444",
          purpose: "repair",
          connection_id: PLAID.id,
          environment: "sandbox",
          state: "waiting",
          institution: null,
          accounts: null,
          outcome: null,
          expires_at: "2026-06-02T12:30:00Z",
          created_at: "2026-06-02T12:00:00Z",
          finished_at: null,
          url: "https://hosted.plaid.example/link/synthetic-repair",
        },
        201,
      ),
    });
    return renderAs(["read", "write", "admin"]);
  }

  it("names Plaid, leaves out SimpleFIN's fetch budget and repairs the link", async () => {
    const { user } = setupPlaid("repair");
    const card = await screen.findByRole("region", { name: "Plaid connection" });
    expect(Object.keys(fields(card))).toEqual(["Synced through", "Last synced"]);
    expect(fields(card)["Synced through"]).toBe("Plaid");
    expect(within(card).getByText("Plaid reported with the latest sync:")).toBeInTheDocument();
    expect(within(card).queryByText(/SimpleFIN/)).not.toBeInTheDocument();
    expect(
      await within(card).findByText(
        "Plaid's cash and the balance less holdings differ by $12.50; no cash adjustment was made.",
      ),
    ).toBeInTheDocument();
    expect(
      within(card).getByText(
        "Holdings count only vested units, so this reads below the broker's balance; no cash adjustment was made.",
      ),
    ).toBeInTheDocument();
    expect(
      within(card).getByText(
        /1 bank or card account at this link is not read: this version reads only investment accounts/,
      ),
    ).toBeInTheDocument();

    await user.click(within(card).getByRole("button", { name: "Repair Example Brokerage" }));
    expect(apiMock.POST).toHaveBeenCalledWith("/plaid/links", {
      body: { purpose: "repair", connection_id: PLAID.id },
    });
    expect(await within(card).findByRole("link", { name: "Open Plaid" })).toHaveAttribute(
      "href",
      "https://hosted.plaid.example/link/synthetic-repair",
    );
    // Plaid has no date-range fetch: no older history or re-fetch card.
    expect(screen.queryByRole("heading", { name: "Older history" })).not.toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Re-fetch a date range" })).not.toBeInTheDocument();
  });

  it("says Plaid no longer has a link that can only be linked again", async () => {
    setupPlaid("link_again");
    const card = await screen.findByRole("region", { name: "Plaid connection" });
    expect(await within(card).findByText(/Plaid no longer has this link/)).toBeInTheDocument();
    expect(within(card).queryByRole("button", { name: /^Repair/ })).not.toBeInTheDocument();
  });

  it("tells two same-named accounts apart by their masks, and only by them (#961)", async () => {
    // Plaid states each account's mask apart from its name; the admin
    // discovery carries it, so two "Example IRA"s read apart here, and a
    // waiting one is no duplicate of a mapped one with another mask.
    const mapped = row({
      name: "Example IRA",
      mask: "3C45",
      external_id: "acct-ira-1",
      org: "Example Brokerage",
      drift: null,
    });
    const waiting = row({
      name: "Example IRA",
      mask: "12",
      external_id: "acct-ira-2",
      org: "Example Brokerage",
      mapped_account_id: null,
      mapped_account_path: null,
      ledger_balance: null,
      drift: null,
      drift_basis: null,
    });
    setup([mapped, waiting], { ...CONNECTION, provider: "plaid", supports_refetch: false });
    expect(await screen.findByText("· ending 3C45", { exact: false })).toBeInTheDocument();
    expect(screen.getByText("· ending 12", { exact: false })).toBeInTheDocument();
    expect(screen.getAllByText("Example IRA", { exact: false })).toHaveLength(2);
    expect(screen.queryByText(/Looks like a duplicate/)).not.toBeInTheDocument();
  });

  it("keeps the fetch budget on a SimpleFIN connection", async () => {
    setup([]);
    const card = await screen.findByRole("region", { name: "SimpleFIN connection" });
    // The account page's two sync fields, then the day's budget (#1489).
    await waitFor(() =>
      expect(Object.keys(fields(card))).toEqual(["Synced through", "Last synced", "Fetches today"]),
    );
    expect(fields(card)["Synced through"]).toBe("SimpleFIN");
    expect(fields(card)["Fetches today"]).toBe("1 of 24");
  });

  it("says what Sync now covers, and switches it off with when the next request is available (#1203)", async () => {
    setup([], { ...CONNECTION, fetches_today: 24, next_fetch_at: "2099-01-02T15:30:00Z" });
    expect(await screen.findByText("24 of 24")).toBeInTheDocument();
    const button = screen.getByRole("button", { name: "Sync now" });
    expect(button).toHaveAttribute("aria-disabled", "true");
    expect((await hoverTip(button)).textContent).toBe(
      "Today's requests are used. Next request available Jan 2, 2099, 3:30 PM.",
    );
  });

  it("names the connection a Sync now covers while requests remain (#1203)", async () => {
    setup([], { ...CONNECTION, provider: "plaid", one_login: true, supports_refetch: false });
    const button = await screen.findByRole("button", { name: "Sync now" });
    expect(button).not.toHaveAttribute("aria-disabled");
    expect((await hoverTip(button)).textContent).toBe("Syncs every account at this bank login");
  });
});

describe("Connections: removing a SimpleFIN connection (#1124)", () => {
  it("names the accounts first, removes after a confirm, and keeps saying which became manual", async () => {
    let removed = false;
    mockApi({
      "GET /accounts": () =>
        ok(
          removed
            ? [accountOut({ id: "a-1", path: "assets.checking", connection_id: null })]
            : [accountOut({ id: "a-1", path: "assets.checking", connection_id: "conn-1" })],
        ),
      "GET /connections": () => ok([{ ...CONNECTION, status: removed ? "disabled" : "active" }]),
      "GET /config": ok(undefined),
      "GET /connections/{connection_id}/discovered": ok([]),
      "GET /connections/inventory": ok([]),
      "GET /plaid": ok(plaidStatusOut()),
      "POST /connections/{connection_id}/remove": () => {
        removed = true;
        return ok({ connection_id: "conn-1", unmapped_accounts: ["assets.checking"] });
      },
    });
    const { user } = renderAs(["read", "write", "admin"]);

    const card = await screen.findByRole("region", { name: "Remove this SimpleFIN connection" });
    expect(await within(card).findByText(/become manual .*: assets\.checking\./)).toBeInTheDocument();
    const button = within(card).getByRole("button", { name: "Remove connection" });
    expect(button).toBeDisabled();
    await user.click(within(card).getByRole("checkbox", { name: "Remove this connection" }));
    await user.click(button);

    // The connection now reads removed: its card offers nothing, the remove
    // card is gone, and the page still says which accounts became manual.
    expect(await screen.findByText(/This connection no longer syncs/)).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Remove this SimpleFIN connection" })).not.toBeInTheDocument();
    expect(screen.getByRole("status", { name: "Connection removed" })).toHaveTextContent(
      /manual until you map them again: assets\.checking\./,
    );
    expect(apiMock.POST).toHaveBeenCalledWith("/connections/{connection_id}/remove", {
      params: { path: { connection_id: "conn-1" } },
      body: { confirm: true },
    });
  });

  it("offers nothing on a removed connection: no accounts, no sync, no maintenance", async () => {
    mockApi({
      "GET /accounts": ok([]),
      "GET /connections": ok([{ ...CONNECTION, status: "disabled" }]),
      "GET /config": ok(undefined),
      "GET /connections/{connection_id}/discovered": ok([row({ mapped_account_id: null })]),
      "GET /connections/inventory": ok([]),
      "GET /plaid": ok(plaidStatusOut()),
    });
    renderAs(["read", "write", "admin"]);
    const card = await screen.findByRole("region", { name: "SimpleFIN connection" });
    expect(await within(card).findByText(/This connection no longer syncs/)).toBeInTheDocument();
    expect(within(card).queryByRole("button")).not.toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Remove this SimpleFIN connection" })).not.toBeInTheDocument();
    expect(apiMock.GET).not.toHaveBeenCalledWith("/connections/{connection_id}/discovered", expect.anything());
  });
});
