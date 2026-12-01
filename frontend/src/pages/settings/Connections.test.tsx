import { screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { components } from "../../api/schema";
import { apiMock, fail, mockApi, ok } from "../../test/api";
import { meQuery } from "../../lib/me";
import { configOut, plaidStatusOut } from "../../test/fixtures";
import { renderWithProviders } from "../../test/render";
import Connections, { HeldMovements } from "./Connections";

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
  });
});

describe("Connections with Plaid switched off (#1030)", () => {
  it("shows no Plaid text to an admin and calls no /plaid route", async () => {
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
    expect(document.body.textContent).not.toMatch(/plaid/i);
    const calls = [...apiMock.GET.mock.calls, ...apiMock.POST.mock.calls].map(([path]) => path);
    expect(calls.filter((path) => String(path).startsWith("/plaid"))).toEqual([]);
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
          history_pending: true,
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
              history_waiting: "cash_mismatch",
              movements_to_review: { unresolved_cancel: 1 },
              rows_unreadable: 2,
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
              holdings_missing: true,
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
    expect(within(card).getByText(/^Last sync/)).toBeInTheDocument();
    expect(within(card).queryByText(/fetches used today/)).not.toBeInTheDocument();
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
      within(card).getByText("Not updated at the latest sync: Plaid sent no holdings for it."),
    ).toBeInTheDocument();
    // Investment transactions (#688 slice 2).
    expect(within(card).getByText(/Plaid's cash and the balance less holdings disagree/)).toBeInTheDocument();
    expect(
      within(card).getByText(/Held for you to look at: a cancellation Purser could not match \(1\)/),
    ).toBeInTheDocument();
    expect(within(card).getByText(/Investment history may still be arriving/)).toBeInTheDocument();
    expect(
      within(card).getByText(/2 transaction\(s\) from the provider had a field Purser cannot read/),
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
    setup([mapped, waiting], { ...CONNECTION, provider: "plaid" });
    expect(await screen.findByText("· ending 3C45", { exact: false })).toBeInTheDocument();
    expect(screen.getByText("· ending 12", { exact: false })).toBeInTheDocument();
    expect(screen.getAllByText("Example IRA", { exact: false })).toHaveLength(2);
    expect(screen.queryByText(/Looks like a duplicate/)).not.toBeInTheDocument();
  });

  it("keeps the fetch budget on a SimpleFIN connection", async () => {
    setup([]);
    expect(await screen.findByText(/1 of 24 fetches used today/)).toBeInTheDocument();
  });
});


describe("Share movements held for a person (#688 slice 2)", () => {
  const brief = {
    kind: "buy",
    occurred_on: "2026-06-01",
    posted_on: "2026-06-01",
    symbol: "AAAX",
    quantity: "3.000000",
    amount: "-30.0000",
    provider_type: "buy",
    provider_subtype: "buy",
  };

  it("matches a cancellation to the movement it cancels, or takes it as cash only", async () => {
    mockApi({
      "GET /accounts/{account_id}/share-movements/review": ok({
        items: [
          {
            ...brief,
            id: "m-cancel",
            kind: "cancel",
            quantity: "0.000000",
            amount: "30.0000",
            provider_type: "cancel",
            review: "unresolved_cancel",
            actions: ["cancels", "cash_only"],
            candidates: [{ ...brief, id: "m-buy" }],
          },
        ],
      }),
      "POST /accounts/{account_id}/share-movements/{movement_id}/resolve": ok({
        movement_id: "m-cancel",
        action: "cancels",
        cancels_id: "m-buy",
        cash_rows_imported: 1,
      }),
    });
    const { user } = renderWithProviders(
      <HeldMovements accountId="acc-1" counts={{ unresolved_cancel: 1 }} canResolve />,
    );
    expect(screen.getByText(/Held for you to look at: a cancellation Purser could not match \(1\)/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Resolve it" }));
    const list = await screen.findByRole("list", { name: "Held share movements" });
    expect(within(list).getByRole("combobox", { name: "The movement it cancels" })).toHaveValue("m-buy");
    await user.click(within(list).getByRole("button", { name: "It cancels this" }));
    await waitFor(() =>
      expect(apiMock.POST).toHaveBeenCalledWith(
        "/accounts/{account_id}/share-movements/{movement_id}/resolve",
        {
          params: { path: { account_id: "acc-1", movement_id: "m-cancel" } },
          body: { action: "cancels", cancels_id: "m-buy", change: false },
        },
      ),
    );
    expect(within(list).getByRole("button", { name: "Cash only" })).toBeInTheDocument();
  });

  it("marks an adjustment seen, and offers nothing to a reader", async () => {
    mockApi({
      "GET /accounts/{account_id}/share-movements/review": ok({
        items: [
          {
            ...brief,
            id: "m-odd",
            kind: "adjustment",
            provider_type: null,
            review: "type_missing",
            actions: ["acknowledged"],
            candidates: [],
          },
        ],
      }),
      "POST /accounts/{account_id}/share-movements/{movement_id}/resolve": ok({
        movement_id: "m-odd",
        action: "acknowledged",
        cancels_id: null,
        cash_rows_imported: 0,
      }),
    });
    const { user, unmount } = renderWithProviders(
      <HeldMovements accountId="acc-1" counts={{ type_missing: 1 }} canResolve />,
    );
    await user.click(screen.getByRole("button", { name: "Resolve it" }));
    await user.click(await screen.findByRole("button", { name: "Mark seen" }));
    await waitFor(() =>
      expect(apiMock.POST).toHaveBeenCalledWith(
        "/accounts/{account_id}/share-movements/{movement_id}/resolve",
        {
          params: { path: { account_id: "acc-1", movement_id: "m-odd" } },
          body: { action: "acknowledged", cancels_id: null, change: false },
        },
      ),
    );
    unmount();
    renderWithProviders(<HeldMovements accountId="acc-1" counts={{ type_missing: 1 }} canResolve={false} />);
    expect(screen.queryByRole("button", { name: "Resolve it" })).not.toBeInTheDocument();
  });
});


describe("Changing a resolution (#688 slice 2)", () => {
  it("offers Change beside a resolved cancellation and sends change: true", async () => {
    const brief = {
      kind: "buy",
      occurred_on: "2026-06-01",
      posted_on: "2026-06-01",
      symbol: "AAAX",
      quantity: "3.000000",
      amount: "-30.0000",
      provider_type: "buy",
      provider_subtype: "buy",
    };
    mockApi({
      "GET /accounts/{account_id}/share-movements/review": ok({
        items: [
          {
            ...brief,
            id: "m-cancel",
            kind: "cancel",
            quantity: "0.000000",
            provider_type: "cancel",
            review: "unresolved_cancel",
            actions: ["cancels", "cash_only"],
            candidates: [{ ...brief, id: "m-buy" }],
            resolution: { action: "cash_only", cancels_id: null },
          },
        ],
      }),
      "POST /accounts/{account_id}/share-movements/{movement_id}/resolve": ok({
        movement_id: "m-cancel",
        action: "cancels",
        cancels_id: "m-buy",
        supersedes_id: "r-1",
        cash_rows_imported: 0,
      }),
    });
    const { user } = renderWithProviders(
      <HeldMovements accountId="acc-1" counts={{}} resolved={1} canResolve />,
    );
    expect(screen.getByText(/Share movements you resolved: 1/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Review it" }));
    expect(await screen.findByText(/Resolved: cash only/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Change" }));
    await user.click(screen.getByRole("button", { name: "It cancels this" }));
    await waitFor(() =>
      expect(apiMock.POST).toHaveBeenCalledWith(
        "/accounts/{account_id}/share-movements/{movement_id}/resolve",
        {
          params: { path: { account_id: "acc-1", movement_id: "m-cancel" } },
          body: { action: "cancels", cancels_id: "m-buy", change: true },
        },
      ),
    );
  });
});
