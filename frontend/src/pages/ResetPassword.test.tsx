import { screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { apiMock, fail, mockApi, ok } from "../test/api";
import { renderWithProviders } from "../test/render";
import ResetPassword, { afterReset } from "./ResetPassword";

const methods = {
  password: true,
  oidc: false,
  forgot_password_url: "https://docs.example.com/how-to/forgot-password/",
};

const REFUSED = "That email and code do not match, or the code was used, replaced or has expired.";

async function fill(user: ReturnType<typeof renderWithProviders>["user"], again = "a-new-passphrase") {
  await user.type(screen.getByLabelText("Email"), "member@example.com");
  await user.type(screen.getByLabelText("One-time code"), "k7qm 2xpa 9tdw 4hrc");
  await user.type(screen.getByLabelText("New password (8+ characters)"), "a-new-passphrase");
  await user.type(screen.getByLabelText("New password again"), again);
}

describe("ResetPassword", () => {
  const go = vi.spyOn(afterReset, "go").mockImplementation(() => {});
  beforeEach(() => go.mockClear());

  it("says where a code comes from and links the docs page", async () => {
    mockApi({ "GET /auth/methods": ok(methods) });
    renderWithProviders(<ResetPassword />, { route: "/reset-password" });

    // Right for someone new, too, who never had a password to forget (#1556).
    expect(screen.getByRole("heading", { name: "Set your password" })).toBeInTheDocument();
    expect(screen.getByText(/the one-time code you were given and a password of your choice/)).toBeInTheDocument();
    expect(screen.getByText(/purser reset-password you@example.com/)).toBeInTheDocument();
    expect(await screen.findByRole("link", { name: "Step-by-step help" })).toHaveAttribute(
      "href",
      methods.forgot_password_url,
    );
    expect(screen.getByRole("link", { name: "Back to sign in" })).toBeInTheDocument();
  });

  it("posts the email, the code as typed and the new password, then hands over", async () => {
    mockApi({
      "GET /auth/methods": ok(methods),
      "POST /auth/password/reset": ok({ id: "u-2", email: "member@example.com" }),
    });
    const { user } = renderWithProviders(<ResetPassword />);
    await fill(user);
    await user.click(screen.getByRole("button", { name: "Set password" }));

    await waitFor(() => expect(go).toHaveBeenCalledOnce());
    expect(apiMock.POST).toHaveBeenCalledWith("/auth/password/reset", {
      body: {
        email: "member@example.com",
        code: "k7qm 2xpa 9tdw 4hrc",
        new_password: "a-new-passphrase",
      },
    });
  });

  it("will not send until the two passwords match, and says why", async () => {
    mockApi({ "GET /auth/methods": ok(methods) });
    const { user } = renderWithProviders(<ResetPassword />);
    const submit = screen.getByRole("button", { name: "Set password" });
    expect(submit).toBeDisabled();
    expect(submit).toHaveAccessibleDescription("Enter your email.");
    await fill(user, "something-else");
    expect(submit).toBeDisabled();
    expect(submit).toHaveAccessibleDescription("The two passwords are not the same.");
    expect(apiMock.POST).not.toHaveBeenCalled();
  });

  it("shows the server's one answer for a refused code", async () => {
    mockApi({
      "GET /auth/methods": ok(methods),
      "POST /auth/password/reset": fail(403, REFUSED),
    });
    const { user } = renderWithProviders(<ResetPassword />);
    await fill(user);
    await user.click(screen.getByRole("button", { name: "Set password" }));

    expect(await screen.findByText(REFUSED)).toBeInTheDocument();
    expect(go).not.toHaveBeenCalled();
  });

  it("names the account a signed-in browser is on, and what using a code does to it", () => {
    mockApi({ "GET /auth/methods": ok(methods) });
    renderWithProviders(<ResetPassword signedInAs="admin@example.com" />);
    expect(
      screen.getByText(
        "This browser is signed in as admin@example.com; setting a password here signs it in as the account the code is for.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Back to Purser" })).toHaveAttribute("href", "/");
  });
});
