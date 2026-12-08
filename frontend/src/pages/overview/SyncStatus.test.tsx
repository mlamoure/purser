import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import { apiMock, fail, mockApi, ok } from "../../test/api";
import { renderWithProviders } from "../../test/render";
import { hoverTip } from "../../test/tooltip";
import { connectionOut, routeOverview, syncEntry, syncFailure } from "../../test/overview";
import { meQuery } from "../../lib/me";
import { SyncStatus } from "./SyncStatus";

const hoursAgo = (h: number) => new Date(Date.now() - h * 3_600_000).toISOString();

function asAdmin(view: ReturnType<typeof renderWithProviders>, admin = true) {
  view.queryClient.setQueryData(meQuery.queryKey, {
    scopes: admin ? ["read", "write", "admin"] : ["read", "write"],
  } as never);
}

describe("SyncStatus", () => {
  it("says when the newest connection synced, linking to Settings, Connections", async () => {
    routeOverview({
      connections: [connectionOut({ id: "c-1", last_fetch_at: hoursAgo(5) }), connectionOut({ id: "c-2", last_fetch_at: hoursAgo(2) })],
    });
    renderWithProviders(<SyncStatus />);
    const link = await screen.findByRole("link", { name: "Bank feed synced 2 hours ago" });
    expect(link).toHaveAttribute("href", "/settings/connections");
    // The exact time is a Hint (#1114).
    expect(link).not.toHaveAttribute("title");
    expect((await hoverTip(link)).textContent).toMatch(/\d{4}/);
  });

  it("shows nothing without a connection", async () => {
    routeOverview();
    const view = renderWithProviders(<SyncStatus />);
    asAdmin(view);
    await waitFor(() => expect(apiMock.GET).toHaveBeenCalledWith("/connections"));
    expect(screen.queryByText(/Bank feed/)).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Sync now" })).not.toBeInTheDocument();
  });

  it("says a connection that never fetched has not synced", async () => {
    routeOverview({ connections: [connectionOut({ last_fetch_at: null })] });
    renderWithProviders(<SyncStatus />);
    expect(await screen.findByRole("link", { name: "Bank feed not synced yet" })).toBeInTheDocument();
  });

  it("syncs every connection with one request, and says what came in", async () => {
    routeOverview({ connections: [connectionOut({ id: "c-1" }), connectionOut({ id: "c-2" })] });
    mockApi({
      "POST /connections/sync": ok([
        syncEntry({ connection_id: "c-1", accounts: [{ account_id: "a-1", imported: 2, balance_date: "2026-11-16" }] }),
        syncEntry({ connection_id: "c-2", accounts: [{ account_id: "a-2", imported: 1, balance_date: "2026-11-16" }] }),
      ]),
    });
    const view = renderWithProviders(<SyncStatus />);
    asAdmin(view);
    const button = await screen.findByRole("button", { name: "Sync now" });
    // What it covers is a Hint (#1114).
    expect((await hoverTip(button)).textContent).toBe("Syncs every connected account");
    await userEvent.click(button);
    expect(await screen.findByRole("status")).toHaveTextContent("3 new transactions · 2 connections synced");
    expect(apiMock.POST).toHaveBeenCalledTimes(1);
    expect(apiMock.POST).toHaveBeenCalledWith("/connections/sync");
  });

  it("names a connection that failed by its provider, and the others still count", async () => {
    routeOverview({ connections: [connectionOut({ id: "c-1" }), connectionOut({ id: "c-2", provider: "plaid" })] });
    mockApi({
      "POST /connections/sync": ok([
        syncEntry({ connection_id: "c-1", accounts: [{ account_id: "a-1", imported: 1, balance_date: null }] }),
        syncFailure("c-2", "plaid", "the bank is unreachable"),
      ]),
    });
    const view = renderWithProviders(<SyncStatus />);
    asAdmin(view);
    await userEvent.click(await screen.findByRole("button", { name: "Sync now" }));
    expect(await screen.findByRole("status")).toHaveTextContent(
      "1 new transaction · 1 of 2 connections synced · Plaid did not sync: the bank is unreachable",
    );
  });

  it("reports a failed request in the server's words", async () => {
    routeOverview({ connections: [connectionOut()] });
    mockApi({ "POST /connections/sync": fail(409, "the encryption key is missing") });
    const view = renderWithProviders(<SyncStatus />);
    asAdmin(view);
    await userEvent.click(await screen.findByRole("button", { name: "Sync now" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Sync failed: the encryption key is missing");
  });

  it("offers Sync now to a member as well (decision 237)", async () => {
    routeOverview({ connections: [connectionOut()] });
    mockApi({ "POST /connections/sync": ok([syncEntry()]) });
    const view = renderWithProviders(<SyncStatus />);
    asAdmin(view, false);
    expect(await screen.findByRole("link", { name: /Bank feed synced/ })).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Sync now" }));
    expect(await screen.findByRole("status")).toHaveTextContent("No new transactions · 1 connection synced");
  });

  it("offers no Sync now when every connection is removed", async () => {
    routeOverview({ connections: [connectionOut({ status: "disabled" })] });
    renderWithProviders(<SyncStatus />);
    expect(await screen.findByRole("link", { name: /Bank feed synced/ })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Sync now" })).not.toBeInTheDocument();
  });
});
