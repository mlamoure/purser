import { screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { apiMock, fail, mockApi, ok } from "../../test/api";
import { renderWithProviders } from "../../test/render";
import ChangePassword from "./ChangePassword";

async function fill(user: ReturnType<typeof renderWithProviders>["user"]) {
  await user.type(screen.getByLabelText("Current password"), "old-passphrase");
  await user.type(screen.getByLabelText("New password"), "new-passphrase");
  await user.type(screen.getByLabelText("New password again"), "new-passphrase");
}

describe("ChangePassword", () => {
  it("changes the password, says what it signed out and clears the form", async () => {
    mockApi({ "POST /auth/password": ok({ sessions_ended: 2 }) });
    const { user } = renderWithProviders(<ChangePassword />);
    expect(screen.getByText(/keep working/)).toBeInTheDocument();
    // For someone added under Users who signs in with SSO, too (#1556).
    expect(screen.getByText(/Never chose a password, or forgot it\? An administrator can give you/)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "one-time code" })).toHaveAttribute("href", "/reset-password");
    await fill(user);
    await user.click(screen.getByRole("button", { name: "Change password" }));

    expect(await screen.findByRole("status")).toHaveTextContent(
      "Password changed. 2 other sign-ins were signed out.",
    );
    expect(apiMock.POST).toHaveBeenCalledWith("/auth/password", {
      body: { current_password: "old-passphrase", new_password: "new-passphrase" },
    });
    expect(screen.getByLabelText("Current password")).toHaveValue("");
  });

  it("shows the refusal for a wrong current password", async () => {
    mockApi({ "POST /auth/password": fail(403, "The current password is not right.") });
    const { user } = renderWithProviders(<ChangePassword />);
    await fill(user);
    await user.click(screen.getByRole("button", { name: "Change password" }));
    expect(await screen.findByText("The current password is not right.")).toBeInTheDocument();
  });

  it("will not send a short password, and says why", async () => {
    const { user } = renderWithProviders(<ChangePassword />);
    await user.type(screen.getByLabelText("Current password"), "old-passphrase");
    await user.type(screen.getByLabelText("New password"), "short");
    const submit = screen.getByRole("button", { name: "Change password" });
    expect(submit).toBeDisabled();
    expect(submit).toHaveAccessibleDescription("The new password needs at least 8 characters.");
  });

  it("tells an SSO-only person there is no password to change", () => {
    const { queryClient } = renderWithProviders(<ChangePassword />);
    queryClient.setQueryData(["me"], { user: { has_password: false }, scopes: ["read"] });
    return screen
      .findByText("You sign in through SSO, so you have no Purser password to change.")
      .then((el) => {
        expect(el).toBeInTheDocument();
        expect(screen.queryByLabelText("Current password")).not.toBeInTheDocument();
      });
  });
});
