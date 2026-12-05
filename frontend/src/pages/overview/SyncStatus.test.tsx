import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import { apiMock, fail, mockApi, ok } from "../../test/api";
import { renderWithProviders } from "../../test/render";
import { hoverTip } from "../../test/tooltip";
import { connectionOut, routeOverview } from "../../test/overview";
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

  it("lets an admin sync every connection", async () => {
    routeOverview({ connections: [connectionOut({ id: "c-1" }), connectionOut({ id: "c-2" })] });
    mockApi({ "POST /connections/{connection_id}/sync": ok({}) });
    const view = renderWithProviders(<SyncStatus />);
    asAdmin(view);
    await userEvent.click(await screen.findByRole("button", { name: "Sync now" }));
    await waitFor(() =>
      expect(apiMock.POST).toHaveBeenCalledWith("/connections/{connection_id}/sync", {
        params: { path: { connection_id: "c-2" } },
      }),
    );
    expect(apiMock.POST).toHaveBeenCalledWith("/connections/{connection_id}/sync", {
      params: { path: { connection_id: "c-1" } },
    });
  });

  it("reports a failed sync", async () => {
    routeOverview({ connections: [connectionOut()] });
    mockApi({ "POST /connections/{connection_id}/sync": fail(502, "bank unreachable") });
    const view = renderWithProviders(<SyncStatus />);
    asAdmin(view);
    await userEvent.click(await screen.findByRole("button", { name: "Sync now" }));
    expect(await screen.findByText("Sync failed: bank unreachable")).toBeInTheDocument();
  });

  it("offers no Sync now to a member", async () => {
    routeOverview({ connections: [connectionOut()] });
    const view = renderWithProviders(<SyncStatus />);
    asAdmin(view, false);
    expect(await screen.findByRole("link", { name: /Bank feed synced/ })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Sync now" })).not.toBeInTheDocument();
  });
});
