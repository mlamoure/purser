import { screen, waitFor } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { apiMock, mockApi, ok } from "../../test/api";
import { configOut } from "../../test/fixtures";
import { renderWithProviders } from "../../test/render";
import AskBefore from "./AskBefore";

describe("Settings, Agents & API: Ask me before (#722)", () => {
  it("shows never by default, says what it asks about, and saves a new choice", async () => {
    mockApi({ "GET /config": ok(configOut()), "PUT /config": ok(configOut({ ask_before: "always" })) });
    const { user } = renderWithProviders(<AskBefore />);

    const select = await screen.findByLabelText("Ask me before");
    expect(select).toHaveValue("never");
    expect(screen.getByText(/closing a hand-valued asset/)).toBeInTheDocument();
    expect(screen.getByText(/nobody at the keyboard/)).toBeInTheDocument();
    // A courtesy, not a security boundary (#740).
    expect(screen.getByText(/a courtesy for a well-behaved agent, not a lock/)).toBeInTheDocument();
    await user.selectOptions(select, "when_supported");
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(apiMock.PUT).toHaveBeenCalledWith("/config", { body: { ask_before: "when_supported" } }),
    );
    expect(await screen.findByText("Saved.")).toBeInTheDocument();
  });

  it("shows the stored choice", async () => {
    mockApi({ "GET /config": ok(configOut({ ask_before: "always" })) });
    renderWithProviders(<AskBefore />);
    expect(await screen.findByLabelText("Ask me before")).toHaveValue("always");
  });
});
