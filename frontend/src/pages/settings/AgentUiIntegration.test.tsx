import { sessionOut } from "../../test/fixtures";
import { act, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { AgentProvider } from "../../agent-ui/AgentProvider";
import { createMockAgentUi, MOCK_MATERIAL_ICON } from "../../agent-ui/testClient";
import { meQuery } from "../../lib/me";
import { renderWithProviders } from "../../test/render";
import AgentUiIntegration, { AgentSettingsForm } from "./AgentUiIntegration";

const agent = { state: "never" as const, name: "Agent" };
const settings = { enabled: true, customName: "", icon: null, expireDays: 7 };

function form({ isAdmin = true, onSave = vi.fn(async () => {}) } = {}) {
  const view = renderWithProviders(
    <AgentSettingsForm agent={agent} settings={settings} isAdmin={isAdmin} onSave={onSave} onConnect={vi.fn()} />,
  );
  return { ...view, onSave };
}

describe("Agent Purser UI integration settings", () => {
  it("previews the custom name and when the bar is hidden", async () => {
    const { user } = form();
    const name = screen.getByRole("textbox", { name: "Custom name" });
    expect(name).toHaveAttribute("placeholder", "Agent");
    expect(name).toHaveAttribute("maxlength", "40");
    await user.type(name, "Ledger helper");
    const preview = screen.getByRole("group", { name: "Preview of the agent group" });
    expect(within(preview).getByRole("button", { name: "Ask Ledger helper" })).toBeInTheDocument();
    await user.click(screen.getByRole("switch", { name: "Show agent tools" }));
    expect(screen.queryByRole("group", { name: "Preview of the agent group" })).not.toBeInTheDocument();
    expect(screen.getByText("Agent tools are hidden.")).toBeInTheDocument();
  });

  it("checks expiry and the Material icon name before saving", async () => {
    const { user, onSave } = form();
    const expiry = screen.getByRole("spinbutton", { name: "Unanswered items expire after" });
    await user.clear(expiry);
    await user.type(expiry, "91");
    expect(screen.getByText(/whole number from 1 to 90/)).toBeInTheDocument();
    const save = screen.getByRole("button", { name: "Save" });
    expect(save).toBeDisabled();
    await user.clear(expiry);
    await user.type(expiry, "14");
    await user.click(screen.getByRole("radio", { name: "Material icon" }));
    await user.type(screen.getByRole("textbox", { name: "Material icon name" }), "bad-icon");
    expect(save).toBeDisabled();
    await user.click(screen.getByRole("button", { name: "smart_toy" }));
    await user.click(save);
    expect(onSave).toHaveBeenCalledWith({ ...settings, expireDays: 14, icon: "smart_toy" });
  });

  it("shows a saved Material icon and keeps it if a replacement fails", async () => {
    const client = createMockAgentUi({ state: "connected" });
    const { user, queryClient } = renderWithProviders(
      <AgentProvider client={client} isAdmin><AgentUiIntegration /></AgentProvider>,
    );
    await act(async () => queryClient.setQueryData(meQuery.queryKey, sessionOut({ scopes: ["admin"] })));
    await user.click(await screen.findByRole("button", { name: "terminal" }));
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByText("Agent settings saved.")).toBeInTheDocument();

    const bar = screen.getByRole("group", { name: "Your AI agent, Agent" });
    const preview = screen.getByRole("group", { name: "Preview of the agent group" });
    const savedIcon = () => [bar, preview].map(
      (group) => group.querySelector<HTMLElement>("[style*=mask-image]")?.style.maskImage,
    );
    expect(savedIcon()).toEqual([expect.stringContaining(MOCK_MATERIAL_ICON), expect.stringContaining(MOCK_MATERIAL_ICON)]);

    const input = screen.getByRole("textbox", { name: "Material icon name" });
    await user.clear(input);
    await user.type(input, "missing_robot");
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByText("No Material icon is named 'missing_robot'")).toBeInTheDocument();
    expect(savedIcon()).toEqual([expect.stringContaining(MOCK_MATERIAL_ICON), expect.stringContaining(MOCK_MATERIAL_ICON)]);
  });

  it("lets a member view settings and open the connect steps", () => {
    form({ isAdmin: false });
    expect(screen.getByRole("switch", { name: "Show agent tools" })).toBeDisabled();
    expect(screen.getByRole("textbox", { name: "Custom name" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Show connect steps" })).toBeEnabled();
    expect(screen.queryByRole("button", { name: "Save" })).not.toBeInTheDocument();
  });
});
