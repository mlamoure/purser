import { screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { apiMock, mockApi, ok } from "../../test/api";
import { configOut } from "../../test/fixtures";
import { renderWithProviders } from "../../test/render";
import AskBefore from "./AskBefore";

const LABEL = "Ask me before these changes";

describe("Settings, Agents & API: Ask me before (#722, #779)", () => {
  it("is off by default, says what it asks about, and saves a new choice", async () => {
    mockApi({ "GET /config": ok(configOut()), "PUT /config": ok(configOut({ ask_before: "always" })) });
    const { user } = renderWithProviders(<AskBefore />);

    const select = await screen.findByLabelText(LABEL);
    expect(select).toHaveValue("never");
    expect(within(select).getByRole("option", { name: /^Off: agents make these changes without asking/ })).toBeInTheDocument();
    expect(screen.getByText(/closing a hand-valued asset/)).toBeInTheDocument();
    // A courtesy, not a security boundary (#740).
    expect(screen.getByText(/a courtesy, not a lock/)).toBeInTheDocument();
    expect(screen.getByText(/give it a read-only token/)).toBeInTheDocument();
    await user.selectOptions(select, "when_supported");
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(apiMock.PUT).toHaveBeenCalledWith("/config", { body: { ask_before: "when_supported" } }),
    );
    expect(await screen.findByText("Saved.")).toBeInTheDocument();
  });

  it("explains the elicitation support it needs, and what an app without it gets (#779)", async () => {
    mockApi({ "GET /config": ok(configOut()) });
    renderWithProviders(<AskBefore />);

    expect(await screen.findByRole("heading", { name: "It needs an agent app that can ask" })).toBeInTheDocument();
    // The feature by name, and the two conditions on the app.
    expect(screen.getByText("elicitation")).toBeInTheDocument();
    expect(screen.getByText(/look for "MCP elicitation" in the app's documentation/)).toBeInTheDocument();
    expect(screen.getByText(/MCP version 2026-07-28 or later/)).toBeInTheDocument();
    // What each choice does with an app that cannot ask, and nobody present.
    expect(screen.getByText(/nobody at the keyboard/)).toBeInTheDocument();
    expect(screen.getByText(/changes nothing: the agent goes ahead/)).toBeInTheDocument();
    expect(screen.getByText(/refuses those four changes/)).toBeInTheDocument();
    // Where to see which happened.
    expect(screen.getByRole("link", { name: "audit log" })).toHaveAttribute("href", "/settings/audit");
  });

  it("shows the stored choice", async () => {
    mockApi({ "GET /config": ok(configOut({ ask_before: "always" })) });
    renderWithProviders(<AskBefore />);
    expect(await screen.findByLabelText(LABEL)).toHaveValue("always");
  });
});
