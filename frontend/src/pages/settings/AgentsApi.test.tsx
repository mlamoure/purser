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

  it("names one MCP address everywhere: the server's, not this browser's (#874)", async () => {
    // The page is open at jsdom's origin; the public URL is another address.
    const mcpUrl = "https://purser.example.com/mcp";
    expect(window.location.origin).not.toBe("https://purser.example.com");
    mockApi({
      "GET /tokens": ok([]),
      "GET /config/network": ok(
        networkOut({ public_url: "https://purser.example.com", mcp_url: mcpUrl, reach: "reverse_proxy" }),
      ),
      "POST /tokens": ok({ token: "synthetic-token-value" }, 201),
    });
    const { user } = renderAs(["read", "write", "admin"]);

    await user.type(await screen.findByLabelText("Token name"), "my-agent");
    await user.click(screen.getByRole("button", { name: "Create token" }));
    await screen.findByText("synthetic-token-value");

    // The summary card, the token card and the client snippet all say it.
    expect(await screen.findAllByText(mcpUrl)).toHaveLength(2);
    expect(screen.getByText(new RegExp(`claude mcp add .* ${mcpUrl} --header`))).toBeInTheDocument();
    expect(document.body.textContent).not.toContain(`${window.location.origin}/mcp`);
    await user.click(screen.getByRole("button", { name: "Copy MCP URL" }));
    expect(await navigator.clipboard.readText()).toBe(mcpUrl);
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
