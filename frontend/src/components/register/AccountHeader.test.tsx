import { cleanup, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { apiMock, mockApi, ok } from "../../test/api";
import { accountOut } from "../../test/fixtures";
import { meQuery } from "../../lib/me";
import { renderWithProviders } from "../../test/render";
import { AccountHeader } from "./AccountHeader";

async function choose(user: ReturnType<typeof renderWithProviders>["user"], item: string) {
  await user.click(screen.getByRole("button", { name: "Account options" }));
  await user.click(await screen.findByRole("menuitem", { name: item }));
}

describe("AccountHeader (#824)", () => {
  it("shows a breadcrumb, the name, one line about the account and the balance, never the internal path", () => {
    renderWithProviders(
      <AccountHeader account={accountOut({ name: "Everyday", balance: "6730.8300", min_balance: null })} />,
    );
    const crumbs = screen.getByRole("navigation", { name: "Breadcrumb" });
    expect(crumbs).toHaveTextContent("Accounts›Everyday");
    expect(screen.getByRole("link", { name: "Accounts" })).toHaveAttribute("href", "/accounts");
    expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent("Everyday");
    expect(screen.getByText("Checking account · no minimum balance set")).toBeInTheDocument();
    expect(screen.getByText("$6,730.83")).toBeInTheDocument();
    expect(screen.queryByText("assets.checking")).not.toBeInTheDocument();
  });

  it("says when the bank feed last synced", () => {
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
    renderWithProviders(<AccountHeader account={accountOut({ connection_id: "conn-1", min_balance: "500.0000" })} />);
    return waitFor(() =>
      expect(
        screen.getByText("Checking account · from your bank feed, synced 2 hours ago · minimum balance $500.00"),
      ).toBeInTheDocument(),
    );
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
      "Rename…",
      "Set minimum balance…",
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
    const session: Record<string, unknown> = { scopes: ["admin"] };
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
