import { screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { meQuery } from "../../lib/me";
import { apiMock, mockApi, ok } from "../../test/api";
import { networkOut } from "../../test/fixtures";
import { renderWithProviders } from "../../test/render";
import AgentsApi from "./AgentsApi";

function renderAs(scopes: string[]) {
  const view = renderWithProviders(<AgentsApi />);
  view.queryClient.setQueryData(meQuery.queryKey, { scopes } as never);
  return view;
}

describe("Settings, Agents & API: the Tokens tab (#542, #771)", () => {
  it("shows an admin where agents connect and the tokens, and nothing from the other tabs", async () => {
    mockApi({ "GET /tokens": ok([]), "GET /config/network": ok(networkOut()) });
    renderAs(["read", "write", "admin"]);

    expect(await screen.findByRole("heading", { name: "API tokens" })).toBeInTheDocument();
    // The address agents use, next to the connection steps; the whole picture is under General.
    expect(await screen.findByRole("heading", { name: "Where agents connect" })).toBeInTheDocument();
    expect(await screen.findByRole("link", { name: "How Purser is reached" })).toHaveAttribute(
      "href",
      "/settings/general",
    );
    expect(screen.queryByRole("heading", { name: "How Purser is reached" })).not.toBeInTheDocument();
    // Privacy is the agent's per-call choice: nothing to set (#613).
    expect(screen.queryByText("Privacy with agents")).not.toBeInTheDocument();
    // Tabs of their own (#771, #779).
    expect(screen.queryByRole("heading", { name: "Login sessions" })).not.toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Event subscriptions" })).not.toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Ask me before" })).not.toBeInTheDocument();
    expect(apiMock.GET).not.toHaveBeenCalledWith("/config");
    expect(apiMock.GET).not.toHaveBeenCalledWith("/events/subscriptions");
  });

  it("gives a member the tokens without reading an admin route", async () => {
    mockApi({ "GET /tokens": ok([]) });
    renderAs(["read", "write"]);

    expect(await screen.findByRole("heading", { name: "API tokens" })).toBeInTheDocument();
    expect(screen.getByText(/Only an admin can create API tokens/)).toBeInTheDocument();
    expect(apiMock.GET).not.toHaveBeenCalledWith("/config");
    // The network report is admin configuration (#632).
    expect(screen.queryByRole("heading", { name: "Where agents connect" })).not.toBeInTheDocument();
    expect(apiMock.GET).not.toHaveBeenCalledWith("/config/network");
    expect(apiMock.GET).not.toHaveBeenCalledWith("/events/subscriptions");
  });
});
