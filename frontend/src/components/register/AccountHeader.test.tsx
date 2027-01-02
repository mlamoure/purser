import { cleanup, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { apiMock, fail, mockApi, ok } from "../../test/api";
import { sessionOut, accountOut } from "../../test/fixtures";
import { connectionOut, syncEntry } from "../../test/overview";
import { fields } from "../../test/fields";
import { hoverTip } from "../../test/tooltip";
import { meQuery } from "../../lib/me";
import { renderWithProviders } from "../../test/render";
import { AccountHeader } from "./AccountHeader";

async function choose(user: ReturnType<typeof renderWithProviders>["user"], item: string) {
  await user.click(screen.getByRole("button", { name: "Account options" }));
  await user.click(await screen.findByRole("menuitem", { name: item }));
}

describe("AccountHeader (#824)", () => {
  it("shows a breadcrumb, the type's icon, the name, what is set and the balance, never the internal path", async () => {
    renderWithProviders(
      <AccountHeader account={accountOut({ name: "Everyday", balance: "6730.8300", min_balance: null })} />,
    );
    const crumbs = screen.getByRole("navigation", { name: "Breadcrumb" });
    expect(crumbs).toHaveTextContent("Accounts›Everyday");
    expect(screen.getByRole("link", { name: "Accounts" })).toHaveAttribute("href", "/accounts");
    expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent("Everyday");
    // An account no feed fills says so in one field (#1186); nothing says a
    // minimum balance is not set, and the type is the icon's, on hover (#1489).
    expect(fields()).toEqual({ Transactions: "Entered by hand" });
    expect(screen.queryByText(/minimum balance/i)).toBeNull();
    expect(screen.queryByText(/Checking/)).toBeNull();
    const icon = screen.getByRole("img", { name: "Checking account" });
    expect(screen.getByRole("heading", { level: 1 })).toContainElement(icon);
    expect((await hoverTip(icon)).textContent).toBe("Checking account");
    expect(screen.getByText("$6,730.83")).toBeInTheDocument();
    expect(screen.queryByText("assets.checking")).not.toBeInTheDocument();
  });

  it("offers an optional credit limit in place of a minimum on cards", async () => {
    mockApi({ "PATCH /accounts/{account_id}": ok({}) });
    const { user } = renderWithProviders(<AccountHeader account={accountOut({ type: "credit_card" })} />);
    expect(screen.queryByText(/minimum balance/i)).toBeNull();
    await user.click(screen.getByRole("button", { name: "Account options" }));
    expect(screen.queryByRole("menuitem", { name: /minimum/i })).toBeNull();
    await user.click(screen.getByRole("menuitem", { name: "Set credit limit…" }));
    const input = screen.getByRole("textbox", { name: "Credit limit" });
    const save = screen.getByRole("button", { name: "Save" });
    await user.type(input, "-100");
    expect(save).toBeDisabled();
    await user.clear(input);
    await user.type(input, "10000");
    await user.click(save);
    expect(apiMock.PATCH).toHaveBeenCalledWith("/accounts/{account_id}", {
      params: { path: { account_id: "a-1" } },
      body: { credit_limit: "10000" },
    });
  });

  it("names the provider its transactions come from, and when it last synced (#1186)", () => {
    mockApi({
      "GET /connections": ok([
        {
          id: "conn-1",
          provider: "simplefin",
          status: "active",
          created_at: "2026-01-05T12:00:00Z",
          last_fetch_at: new Date(Date.now() - 2 * 3600 * 1000).toISOString(),
        },
      ]),
    });
    renderWithProviders(
      <AccountHeader
        account={accountOut({ connection_id: "conn-1", feed_provider: "simplefin", min_balance: "500.0000" })}
      />,
    );
    // The provider is named before the connection answers.
    expect(fields()).toEqual({ "Synced through": "SimpleFIN", "Minimum balance": "$500.00" });
    return waitFor(() => {
      const shown = fields();
      expect(Object.keys(shown)).toEqual(["Synced through", "Last synced", "Minimum balance"]);
      // The local time, then how long ago.
      expect(shown["Last synced"]).toMatch(/^\w{3} \d{1,2}, \d{4}, \d{1,2}:\d{2} [AP]M · 2 hours ago$/);
    });
  });

  it("names a brokerage account's holdings source as its own fact (#1186)", () => {
    mockApi({ "GET /connections": ok([]) });
    const brokerage = (over: Parameters<typeof accountOut>[0]) =>
      accountOut({ name: "Example Brokerage", type: "brokerage", ...over });
    // Transactions and holdings both from the feed.
    const fed = renderWithProviders(
      <AccountHeader account={brokerage({ connection_id: "conn-1", feed_provider: "plaid", holdings_source: "feed" })} />,
    );
    expect(fields()).toEqual({ "Synced through": "Plaid", "Holdings from": "Plaid" });
    expect(screen.getByRole("img", { name: "Brokerage account" })).toBeInTheDocument();
    fed.unmount();
    // Transactions from the feed, holdings entered in Purser.
    const mixed = renderWithProviders(
      <AccountHeader
        account={brokerage({ connection_id: "conn-1", feed_provider: "simplefin", holdings_source: "manual" })}
      />,
    );
    expect(fields()).toEqual({ "Synced through": "SimpleFIN", "Holdings from": "entered in Purser" });
    mixed.unmount();
    // No feed: no provider to name for the holdings either.
    renderWithProviders(<AccountHeader account={brokerage({ holdings_source: "feed" })} />);
    expect(fields()).toEqual({ Transactions: "Entered by hand" });
  });

  it("keeps the holdings switch working, naming the account's provider", async () => {
    mockApi({ "GET /connections": ok([]), "PATCH /accounts/{account_id}": ok({}) });
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
    const view = renderWithProviders(
      <AccountHeader
        account={accountOut({ type: "brokerage", connection_id: "conn-1", feed_provider: "plaid", holdings_source: "feed" })}
      />,
    );
    const session = sessionOut({ scopes: ["admin"] });
    view.queryClient.setQueryData(meQuery.queryKey, session);
    await choose(view.user, "Holdings…");
    const source = await screen.findByLabelText("Holdings source");
    expect(source).toHaveDisplayValue("from Plaid");
    await view.user.selectOptions(source, "entered in Purser");
    expect(confirm).toHaveBeenCalledWith(expect.stringContaining("Its Plaid snapshots stay as history"));
    await waitFor(() =>
      expect(apiMock.PATCH).toHaveBeenCalledWith("/accounts/{account_id}", {
        params: { path: { account_id: "a-1" } },
        body: { holdings_source: "manual" },
      }),
    );
    confirm.mockRestore();
  });

  it("shows a brokerage account's kind and tax type, and sets them from Kind and tax type (#1343)", async () => {
    mockApi({ "GET /connections": ok([]), "PATCH /accounts/{account_id}": ok({}) });
    const view = renderWithProviders(
      <AccountHeader account={accountOut({ type: "brokerage", investment_kind: "roth_ira", investment_group: "retirement",
        tax_treatment: "tax_free" })} />,
    );
    expect(screen.getByText("Roth IRA")).toBeVisible();
    expect(screen.getByText("Tax-free")).toBeVisible();
    await choose(view.user, "Kind and tax type…");
    expect(screen.getByLabelText("Group")).toHaveDisplayValue("Retirement");
    // The kind alone: the server fills the group and tax type it implies.
    await view.user.selectOptions(screen.getByLabelText("Kind"), "hsa");
    await waitFor(() =>
      expect(apiMock.PATCH).toHaveBeenCalledWith("/accounts/{account_id}", {
        params: { path: { account_id: "a-1" } },
        body: { investment_kind: "hsa" },
      }),
    );
    await view.user.selectOptions(screen.getByLabelText("Tax type"), "taxable");
    await waitFor(() =>
      expect(apiMock.PATCH).toHaveBeenLastCalledWith("/accounts/{account_id}", {
        params: { path: { account_id: "a-1" } },
        body: { tax_treatment: "taxable" },
      }),
    );
  });

  it("sets the lots sold first on an account whose holdings are entered in Purser, not on a feed one (#1346)", async () => {
    mockApi({ "GET /connections": ok([]), "PATCH /accounts/{account_id}": ok({}) });
    const view = renderWithProviders(
      <AccountHeader account={accountOut({ type: "brokerage", holdings_source: "manual", investment_kind: "brokerage",
        investment_group: "brokerage", tax_treatment: "taxable" })} />,
    );
    await choose(view.user, "Kind and tax type…");
    const select = screen.getByLabelText("Lots sold first");
    expect(select).toHaveDisplayValue("First in");
    await view.user.selectOptions(select, "hifo");
    await waitFor(() =>
      expect(apiMock.PATCH).toHaveBeenCalledWith("/accounts/{account_id}", {
        params: { path: { account_id: "a-1" } },
        body: { lot_method: "hifo" },
      }),
    );
    cleanup();
    const feed = renderWithProviders(
      <AccountHeader account={accountOut({ type: "brokerage", holdings_source: "feed", investment_kind: "brokerage",
        investment_group: "brokerage", tax_treatment: "taxable" })} />,
    );
    await choose(feed.user, "Kind and tax type…");
    expect(screen.getByLabelText("Kind")).toBeInTheDocument();
    expect(screen.queryByLabelText("Lots sold first")).not.toBeInTheDocument();
  });

  it("offers no kind on an account that is not an investment account", async () => {
    mockApi({ "GET /connections": ok([]) });
    const view = renderWithProviders(<AccountHeader account={accountOut({ type: "checking" })} />);
    expect(screen.queryByText("Taxable")).not.toBeInTheDocument();
    await view.user.click(screen.getByRole("button", { name: "Account options" }));
    expect(screen.queryByRole("menuitem", { name: "Kind and tax type…" })).not.toBeInTheDocument();
  });

  it("keeps the hidden and closed badges, and the brokerage method line", () => {
    renderWithProviders(
      <AccountHeader
        account={accountOut({
          type: "brokerage",
          hidden_at: "2026-11-01T00:00:00Z",
          closed_at: "2026-11-02T00:00:00Z",
          balance: "1500.0000",
          postings_balance: "500.0000",
          balance_method: "postings+holdings",
        })}
      />,
    );
    expect(screen.getByText("hidden")).toBeInTheDocument();
    expect(screen.getByText("closed")).toBeInTheDocument();
    expect(screen.getByText(/cash \$500.00 \+ holdings/)).toBeInTheDocument();
  });

  it("lists the options an open checking account has", async () => {
    const { user } = renderWithProviders(<AccountHeader account={accountOut()} />);
    await user.click(screen.getByRole("button", { name: "Account options" }));
    expect((await screen.findAllByRole("menuitem")).map((i) => i.textContent)).toEqual([
      "Account settings…",
      "Rename…",
      "Account type…",
      "Set minimum balance…",
      "Bank feed settings…",
      "Reconcile…",
      "Hide",
      "Close…",
    ]);
  });

  it("offers a card's statement closing day", async () => {
    const { user } = renderWithProviders(
      <AccountHeader account={accountOut({ type: "credit_card", path: "liabilities.card" })} />,
    );
    await user.click(screen.getByRole("button", { name: "Account options" }));
    expect(await screen.findByRole("menuitem", { name: "Statement closing day…" })).toBeInTheDocument();
  });

  it("renames from the panel the option opens", async () => {
    mockApi({ "PATCH /accounts/{account_id}": ok(accountOut()) });
    const { user } = renderWithProviders(<AccountHeader account={accountOut()} />);
    await choose(user, "Rename…");
    const input = screen.getByRole("textbox", { name: "Account name" });
    await user.clear(input);
    await user.type(input, "Bills account");
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(apiMock.PATCH).toHaveBeenCalledWith("/accounts/{account_id}", {
        params: { path: { account_id: "a-1" } },
        body: { name: "Bills account" },
      }),
    );
  });

  it("hides and unhides", async () => {
    mockApi({ "PATCH /accounts/{account_id}": ok(accountOut()) });
    const { user, unmount } = renderWithProviders(<AccountHeader account={accountOut()} />);
    await choose(user, "Hide");
    expect(apiMock.PATCH).toHaveBeenCalledWith("/accounts/{account_id}", {
      params: { path: { account_id: "a-1" } },
      body: { hidden: true },
    });
    unmount();
    const view = renderWithProviders(<AccountHeader account={accountOut({ hidden_at: "2026-11-01T00:00:00Z" })} />);
    await choose(view.user, "Unhide");
    expect(apiMock.PATCH).toHaveBeenLastCalledWith("/accounts/{account_id}", {
      params: { path: { account_id: "a-1" } },
      body: { hidden: false },
    });
  });

  it("adds and removes a favorite with the star beside the name (#1580)", async () => {
    mockApi({ "PATCH /accounts/{account_id}": ok(accountOut()) });
    const { user, unmount } = renderWithProviders(<AccountHeader account={accountOut({ name: "Everyday" })} />);
    const add = screen.getByRole("button", { name: "Add to favorites" });
    expect(add).toHaveAttribute("aria-pressed", "false");
    expect(add.querySelector("svg")).toHaveAttribute("fill", "none");
    expect((await hoverTip(add)).textContent).toBe("Add to favorites");
    // Beside the heading, not in it.
    expect(screen.getByRole("heading", { level: 1 })).not.toContainElement(add);
    expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent(/^Everyday$/);
    await user.click(add);
    expect(apiMock.PATCH).toHaveBeenCalledWith("/accounts/{account_id}", {
      params: { path: { account_id: "a-1" } },
      body: { favorite: true },
    });
    unmount();
    // A closed account has one too.
    const view = renderWithProviders(
      <AccountHeader
        account={accountOut({ favorite_at: "2026-12-24T12:00:00Z", closed_at: "2026-12-01T00:00:00Z" })}
      />,
    );
    const remove = screen.getByRole("button", { name: "Remove from favorites" });
    expect(remove).toHaveAttribute("aria-pressed", "true");
    expect(remove.querySelector("svg")).toHaveAttribute("fill", "currentColor");
    await view.user.click(remove);
    expect(apiMock.PATCH).toHaveBeenLastCalledWith("/accounts/{account_id}", {
      params: { path: { account_id: "a-1" } },
      body: { favorite: false },
    });
  });

  it("closes with a balancing category, from the Close… panel", async () => {
    mockApi({
      "GET /categories": ok([]),
      "POST /accounts/{account_id}/close": ok(accountOut()),
    });
    const { user } = renderWithProviders(
      <AccountHeader account={accountOut({ balance: "12.5000", postings_balance: "12.5000" })} />,
    );
    await choose(user, "Close…");
    expect(screen.getByText(/Purser will post a final balancing transaction of/)).toHaveTextContent("-$12.50");
    await user.click(screen.getByRole("button", { name: "Confirm close" }));
    await waitFor(() =>
      expect(apiMock.POST).toHaveBeenCalledWith("/accounts/{account_id}/close", {
        params: { path: { account_id: "a-1" } },
        body: { adjustment_category: "expenses.adjustments" },
      }),
    );
  });

  it("closes a loan with its leftover as a change in its balance, no category asked (#815)", async () => {
    mockApi({ "POST /accounts/{account_id}/close": ok(accountOut()) });
    const { user } = renderWithProviders(
      <AccountHeader
        account={accountOut({ type: "loan", path: "liabilities.car", balance: "-250.0000" })}
      />,
    );
    await choose(user, "Close…");
    expect(screen.getByText(/posts this as a change in its balance/)).toBeInTheDocument();
    expect(screen.queryByText("Balancing category")).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Confirm close" }));
    await waitFor(() =>
      expect(apiMock.POST).toHaveBeenCalledWith("/accounts/{account_id}/close", {
        params: { path: { account_id: "a-1" } },
        body: {},
      }),
    );
  });

  it("moves focus into the Close panel, and back to Account options when it closes", async () => {
    mockApi({ "GET /categories": ok([]) });
    const { user } = renderWithProviders(
      <AccountHeader account={accountOut({ balance: "12.5000", postings_balance: "12.5000" })} />,
    );
    await choose(user, "Close…");
    const panel = screen.getByRole("heading", { name: "Close Checking" }).closest("div.rounded-xl") as HTMLElement;
    await waitFor(() => expect(panel).toContainElement(document.activeElement as HTMLElement));
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.queryByRole("heading", { name: "Close Checking" })).not.toBeInTheDocument();
    await waitFor(() => expect(screen.getByRole("button", { name: "Account options" })).toHaveFocus());
  });

  it("moves focus into the Holdings panel and returns it on Done", async () => {
    const { user } = renderWithProviders(
      <AccountHeader account={accountOut({ type: "brokerage", holdings_source: "feed", balance_true_up: true })} />,
    );
    await choose(user, "Holdings…");
    await waitFor(() =>
      expect(screen.getByRole("checkbox", { name: "Keep cash in step with the broker's balance" })).toHaveFocus(),
    );
    await user.click(screen.getByRole("button", { name: "Done" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Account options" })).toHaveFocus());
  });

  it("explains each Holdings switch in visible help text that describes it (#1114)", async () => {
    const { user } = renderWithProviders(
      <AccountHeader account={accountOut({ type: "brokerage", holdings_source: "feed", balance_true_up: true })} />,
    );
    await choose(user, "Holdings…");
    const trueUp = screen.getByRole("checkbox", { name: "Keep cash in step with the broker's balance" });
    const help = screen.getByText(/^After each sync, Purser compares the balance the broker reported/);
    expect(help).toBeVisible();
    expect(help).toHaveTextContent("Turning this off stops future adjustments; past ones stay.");
    expect(trueUp).toHaveAttribute("aria-describedby", help.id);
    expect(trueUp.closest("label")).not.toHaveAttribute("title");
    cleanup();

    // An admin's manual-holdings account: the cash switch, explained the same way.
    const session = sessionOut({ scopes: ["admin"] });
    const admin = renderWithProviders(
      <AccountHeader account={accountOut({ type: "brokerage", holdings_source: "manual" })} />,
    );
    admin.queryClient.setQueryData(meQuery.queryKey, session);
    await choose(admin.user, "Holdings…");
    const cash = await screen.findByRole("checkbox", { name: "Feed balance is cash" });
    expect(cash).toHaveAccessibleDescription(
      "The feed's balance for this account is its cash (a cash sweep), not the account's total value. When on, each sync compares that balance with the account's transactions and reports drift, like a checking account's.",
    );
  });

  it("returns focus to Account options after a rename is saved", async () => {
    mockApi({ "PATCH /accounts/{account_id}": ok(accountOut()) });
    const { user } = renderWithProviders(<AccountHeader account={accountOut()} />);
    await choose(user, "Rename…");
    await waitFor(() => expect(screen.getByRole("textbox", { name: "Account name" })).toHaveFocus());
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Account options" })).toHaveFocus());
  });

  it("offers only Reopen on a closed account, behind a confirm", async () => {
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
    mockApi({ "POST /accounts/{account_id}/reopen": ok(accountOut()) });
    const { user } = renderWithProviders(<AccountHeader account={accountOut({ closed_at: "2026-11-02T00:00:00Z" })} />);
    await user.click(screen.getByRole("button", { name: "Account options" }));
    expect((await screen.findAllByRole("menuitem")).map((i) => i.textContent)).toEqual(["Reopen"]);
    await user.click(screen.getByRole("menuitem", { name: "Reopen" }));
    expect(confirm).toHaveBeenCalled();
    expect(apiMock.POST).toHaveBeenCalledWith("/accounts/{account_id}/reopen", {
      params: { path: { account_id: "a-1" } },
    });
    confirm.mockRestore();
  });
});

describe("AccountHeader: Sync now (#1203)", () => {
  // An open checking account the SimpleFIN connection conn-1 fills, beside
  // another account on the same connection.
  const fed = (over: Parameters<typeof accountOut>[0] = {}) =>
    accountOut({ id: "a-1", connection_id: "conn-1", feed_provider: "simplefin", ...over });
  const connection = (over: Parameters<typeof connectionOut>[0] = {}) =>
    connectionOut({ id: "conn-1", last_fetch_at: new Date(Date.now() - 2 * 3_600_000).toISOString(), ...over });
  const answer = (mine: number, balance_date: string | null = "2026-11-16", over: Parameters<typeof syncEntry>[0] = {}) => {
    const { connection_id: _id, provider: _p, ok: _ok, error: _e, ...single } = syncEntry({
      connection_id: "conn-1",
      accounts: [
        { account_id: "a-1", imported: mine, balance_date },
        { account_id: "a-2", imported: 5, balance_date: "2026-11-17" },
      ],
      ...over,
    });
    return ok(single);
  };

  it("sits beside the synced line, saying a SimpleFIN sync covers the whole connection", async () => {
    mockApi({ "GET /connections": ok([connection()]) });
    renderWithProviders(<AccountHeader account={fed()} />);
    const button = await screen.findByRole("button", { name: "Sync now" });
    expect(fields()["Last synced"]).toMatch(/· 2 hours ago$/);
    expect(button).not.toHaveAttribute("title");
    expect((await hoverTip(button)).textContent).toBe("Syncs every account on this connection");
  });

  it("says a Plaid sync covers every account at the bank login", async () => {
    mockApi({ "GET /connections": ok([connection({ provider: "plaid", one_login: true })]) });
    renderWithProviders(<AccountHeader account={fed({ feed_provider: "plaid" })} />);
    const button = await screen.findByRole("button", { name: "Sync now" });
    expect((await hoverTip(button)).textContent).toBe("Syncs every account at this bank login");
  });

  it("is not offered for a manual account, a closed account or a removed connection", async () => {
    const manual = renderWithProviders(<AccountHeader account={accountOut()} />);
    expect(screen.queryByRole("button", { name: "Sync now" })).not.toBeInTheDocument();
    expect(apiMock.GET).not.toHaveBeenCalledWith("/connections");
    manual.unmount();

    mockApi({ "GET /connections": ok([connection()]) });
    const closed = renderWithProviders(<AccountHeader account={fed({ closed_at: "2026-11-02T00:00:00Z" })} />);
    await screen.findByText("· 2 hours ago", { exact: false });
    expect(screen.queryByRole("button", { name: "Sync now" })).not.toBeInTheDocument();
    closed.unmount();

    mockApi({ "GET /connections": ok([connection({ status: "disabled" })]) });
    renderWithProviders(<AccountHeader account={fed()} />);
    await screen.findByText("· 2 hours ago", { exact: false });
    expect(screen.queryByRole("button", { name: "Sync now" })).not.toBeInTheDocument();
  });

  it("syncs the account's connection and says how many rows came in for this account", async () => {
    mockApi({ "GET /connections": ok([connection()]), "POST /connections/{connection_id}/sync": answer(3) });
    const { user } = renderWithProviders(<AccountHeader account={fed()} />);
    await user.click(await screen.findByRole("button", { name: "Sync now" }));
    expect(await screen.findByRole("status")).toHaveTextContent(/^3 new transactions$/);
    expect(apiMock.POST).toHaveBeenCalledWith("/connections/{connection_id}/sync", {
      params: { path: { connection_id: "conn-1" } },
    });
  });

  it("says one new transaction in the singular", async () => {
    mockApi({ "GET /connections": ok([connection()]), "POST /connections/{connection_id}/sync": answer(1) });
    const { user } = renderWithProviders(<AccountHeader account={fed()} />);
    await user.click(await screen.findByRole("button", { name: "Sync now" }));
    expect(await screen.findByRole("status")).toHaveTextContent(/^1 new transaction$/);
  });

  it("says nothing is new and when the bank last reported, since a sync cannot make a bank report", async () => {
    mockApi({ "GET /connections": ok([connection()]), "POST /connections/{connection_id}/sync": answer(0) });
    const { user } = renderWithProviders(<AccountHeader account={fed()} />);
    await user.click(await screen.findByRole("button", { name: "Sync now" }));
    expect(await screen.findByRole("status")).toHaveTextContent(
      /^No new transactions · Bank last reported Nov 16, 2026$/,
    );
  });

  it("leaves the bank's date out when the bank does not say", async () => {
    mockApi({ "GET /connections": ok([connection()]), "POST /connections/{connection_id}/sync": answer(0, null) });
    const { user } = renderWithProviders(<AccountHeader account={fed()} />);
    await user.click(await screen.findByRole("button", { name: "Sync now" }));
    expect(await screen.findByRole("status")).toHaveTextContent(/^No new transactions$/);
  });

  it("links to Connections when the provider reported something with the sync", async () => {
    mockApi({
      "GET /connections": ok([connection()]),
      "POST /connections/{connection_id}/sync": answer(0, null, { errors: ["Example Bank: a new login is needed"] }),
    });
    const { user } = renderWithProviders(<AccountHeader account={fed()} />);
    await user.click(await screen.findByRole("button", { name: "Sync now" }));
    const line = await screen.findByRole("status");
    expect(line).toHaveTextContent("No new transactions · To review sync issues, see Connections");
    expect(screen.getByRole("link", { name: "see Connections" })).toHaveAttribute("href", "/settings/connections");
  });

  it("shows a refused sync in the server's own words", async () => {
    mockApi({
      "GET /connections": ok([connection()]),
      "POST /connections/{connection_id}/sync": fail(422, "Bridge rate limit reached (24 fetches/day); try later"),
    });
    const { user } = renderWithProviders(<AccountHeader account={fed()} />);
    await user.click(await screen.findByRole("button", { name: "Sync now" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Sync failed: Bridge rate limit reached (24 fetches/day); try later",
    );
  });

  it("is switched off once the day's requests are used, saying when the next is available", async () => {
    mockApi({
      "GET /connections": ok([connection({ fetches_today: 24, next_fetch_at: "2099-01-02T15:30:00Z" })]),
    });
    const { user } = renderWithProviders(<AccountHeader account={fed()} />);
    const button = await screen.findByRole("button", { name: "Sync now" });
    expect(button).toHaveAttribute("aria-disabled", "true");
    expect((await hoverTip(button)).textContent).toBe(
      "Today's requests are used. Next request available Jan 2, 2099, 3:30 PM.",
    );
    // A click sends nothing (no route: an unrouted call would fail the test).
    await user.click(button);
    expect(apiMock.POST).not.toHaveBeenCalled();
  });
});

describe("AccountHeader: account type (#1489, decision 415)", () => {
  it("changes a checking account to savings from Account type…", async () => {
    mockApi({ "PATCH /accounts/{account_id}": ok({}) });
    const { user } = renderWithProviders(<AccountHeader account={accountOut()} />);
    await choose(user, "Account type…");
    const types = screen.getAllByRole("radio");
    expect(types.map((r) => r.closest("label")?.textContent)).toEqual(["Checking", "Savings", "Cash"]);
    expect(screen.getByRole("radio", { name: "Checking" })).toBeChecked();
    // The menu hands focus to the panel's first control.
    await waitFor(() => expect(screen.getByRole("radio", { name: "Checking" })).toHaveFocus());
    expect(screen.getByRole("group", { name: "Account type" })).toHaveAccessibleDescription(
      /Nothing in the register changes/,
    );
    await user.click(screen.getByRole("radio", { name: "Savings" }));
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(apiMock.PATCH).toHaveBeenCalledWith("/accounts/{account_id}", {
      params: { path: { account_id: "a-1" } },
      body: { type: "savings" },
    });
    await waitFor(() => expect(screen.queryByRole("radio")).not.toBeInTheDocument());
  });

  it("saves nothing when the type is left as it was, and shows the server's refusal", async () => {
    mockApi({ "PATCH /accounts/{account_id}": fail(422, "an account's type can change only among cash, checking, savings") });
    const { user } = renderWithProviders(<AccountHeader account={accountOut({ type: "cash" })} />);
    await choose(user, "Account type…");
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(apiMock.PATCH).not.toHaveBeenCalled();
    await choose(user, "Account type…");
    await user.click(screen.getByRole("radio", { name: "Checking" }));
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByText(/can change only among cash, checking, savings/)).toBeInTheDocument();
  });

  it("is not offered for a card, a loan, a brokerage or an asset", async () => {
    mockApi({ "GET /connections": ok([]) });
    for (const over of [
      { type: "credit_card" },
      { type: "loan" },
      { type: "brokerage" },
      { type: "property" },
    ] as const) {
      const view = renderWithProviders(<AccountHeader account={accountOut(over)} />);
      await view.user.click(screen.getByRole("button", { name: "Account options" }));
      expect(screen.queryByRole("menuitem", { name: "Account type…" })).not.toBeInTheDocument();
      view.unmount();
      cleanup();
    }
  });

  it("names a card's statement day as its own field", () => {
    renderWithProviders(<AccountHeader account={accountOut({ type: "credit_card", statement_close_day: 15 })} />);
    expect(fields()).toEqual({ Transactions: "Entered by hand", "Statement closes": "Day 15" });
    expect(screen.getByRole("img", { name: "Credit card" })).toBeInTheDocument();
  });
});

describe("Reconcile… (#1612)", () => {
  const options = async (over: Parameters<typeof accountOut>[0]) => {
    const view = renderWithProviders(<AccountHeader account={accountOut(over)} />);
    await view.user.click(screen.getByRole("button", { name: "Account options" }));
    const names = (await screen.findAllByRole("menuitem")).map((option) => option.textContent);
    view.unmount();
    return names;
  };

  it("is offered on open checking, savings, cash and card accounts, before Hide", async () => {
    for (const type of ["checking", "savings", "cash", "credit_card"] as const) {
      const names = await options({ type });
      expect(names[names.indexOf("Reconcile…") + 1]).toBe("Hide");
    }
    for (const type of ["loan", "property", "brokerage"] as const) {
      expect(await options({ type })).not.toContain("Reconcile…");
    }
    expect(await options({ closed_at: "2026-11-01T12:00:00Z" })).toEqual(["Reopen"]);
  });

  it("opens the dialog, gives focus back on Cancel, and says what a reconcile did", async () => {
    const prototype = HTMLDialogElement.prototype;
    Object.defineProperties(prototype, {
      showModal: { configurable: true, value(this: HTMLDialogElement) { this.open = true; } },
      close: { configurable: true, value(this: HTMLDialogElement) { this.open = false; } },
    });
    mockApi({
      "GET /accounts/{account_id}/not-cleared": ok({
        account_id: "a-1", currency: "USD", as_of: "2026-11-17", cleared_balance: "1900.0000", items: [],
        online_balance: { balance: "1900.0000", statement_balance: "1900.0000", balance_date: "2026-11-17", includes_pending: false },
      }),
      "POST /accounts/{account_id}/reconcile": ok({
        as_of: "2026-11-17", target_balance: "1900.0000", ledger_balance: "1900.0000", cleared_balance: "1900.0000",
        adjustment: "0.0000", included_total: "0.0000", included_count: 0,
      }),
    });
    const { user } = renderWithProviders(<AccountHeader account={accountOut()} />);
    await choose(user, "Reconcile…");
    expect(await screen.findByRole("heading", { name: "Reconcile Checking" })).toHaveFocus();
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.getByRole("button", { name: "Account options" })).toHaveFocus();
    expect(screen.queryByText(/^Reconciled/)).toBeNull();

    await choose(user, "Reconcile…");
    await waitFor(() => expect(screen.getByRole("button", { name: "Done" })).toBeEnabled());
    await user.click(screen.getByRole("button", { name: "Done" }));
    expect(await screen.findByText("Reconciled to $1,900.00 as of Nov 17, 2026.")).toHaveAttribute("role", "status");
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.getByRole("button", { name: "Account options" })).toHaveFocus();
    // The next option takes the line away.
    await choose(user, "Rename…");
    expect(screen.queryByText(/^Reconciled/)).toBeNull();
    Reflect.deleteProperty(prototype, "showModal");
    Reflect.deleteProperty(prototype, "close");
  });
});
