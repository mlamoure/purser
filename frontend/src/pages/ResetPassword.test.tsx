import { screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { apiMock, fail, mockApi, ok } from "../test/api";
import { renderWithProviders } from "../test/render";
import ResetPassword from "./ResetPassword";

const methods = {
  password: true,
  oidc: false,
  forgot_password_url: "https://docs.example.com/how-to/forgot-password/",
};

const REFUSED =
  "That email and reset code do not match an outstanding reset, or the code has expired.";

async function fill(user: ReturnType<typeof renderWithProviders>["user"], again = "a-new-passphrase") {
  await user.type(screen.getByLabelText("Email"), "member@example.com");
  await user.type(screen.getByLabelText("Reset code"), "k7qm 2xpa 9tdw 4hrc");
  await user.type(screen.getByLabelText("New password (8+ characters)"), "a-new-passphrase");
  await user.type(screen.getByLabelText("New password again"), again);
}

describe("ResetPassword", () => {
  it("says where a code comes from and links the docs page", async () => {
    mockApi({ "GET /auth/methods": ok(methods) });
    renderWithProviders(<ResetPassword onReset={vi.fn()} />, { route: "/reset-password" });

    expect(screen.getByRole("heading", { name: "Forgot your password?" })).toBeInTheDocument();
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
    const onReset = vi.fn();
    const { user } = renderWithProviders(<ResetPassword onReset={onReset} />);
    await fill(user);
    await user.click(screen.getByRole("button", { name: "Set new password" }));

    await waitFor(() => expect(onReset).toHaveBeenCalledOnce());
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
    const { user } = renderWithProviders(<ResetPassword onReset={vi.fn()} />);
    const submit = screen.getByRole("button", { name: "Set new password" });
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
    const onReset = vi.fn();
    const { user } = renderWithProviders(<ResetPassword onReset={onReset} />);
    await fill(user);
    await user.click(screen.getByRole("button", { name: "Set new password" }));

    expect(await screen.findByText(REFUSED)).toBeInTheDocument();
    expect(onReset).not.toHaveBeenCalled();
  });
});
