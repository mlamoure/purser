import { screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { components } from "../../api/schema";
import { apiMock, fail, mockApi, ok } from "../../test/api";
import { renderWithProviders } from "../../test/render";
import Users from "./Users";

import { rowMenuItems } from "../../test/rowMenu";
/** Choose `item` from the ⋯ menu of the row named `name` (#1498). */
async function choose(user: ReturnType<typeof renderWithProviders>["user"], name: string, item: string) {
  await user.click(await screen.findByRole("button", { name: `More actions for ${name}` }));
  await user.click(await screen.findByRole("menuitem", { name: item }));
}


type UserOut = components["schemas"]["UserOut"];

const userRow = (over: Partial<UserOut> = {}): UserOut => ({
  id: "u-1",
  email: "admin@example.test",
  display_name: null,
  role: "admin",
  has_password: true,
  has_oidc: false,
  oidc_issuer: null,
  created_at: "2026-01-05T12:00:00Z",
  ...over,
});

function addUserForm() {
  return {
    email: screen.getByLabelText("Email"),
    password: screen.getByLabelText("Password"),
    role: screen.getByLabelText("Role"),
    submit: screen.getByRole("button", { name: "Add user" }),
  };
}

describe("Users", () => {
  it("lists users with their role and sign-in methods", async () => {
    mockApi({ "GET /users": ok([userRow({ has_oidc: true })]) });
    renderWithProviders(<Users />);

    const row = (await screen.findByText("admin@example.test")).closest("tr")!;
    expect(within(row).getByText("admin")).toBeInTheDocument();
    expect(within(row).getByText("password")).toBeInTheDocument();
    expect(within(row).getByText("oidc")).toBeInTheDocument();
  });

  it("adds a user, then refreshes the list and clears the form", async () => {
    const users = [userRow()];
    mockApi({
      "GET /users": () => ok([...users]),
      "POST /users": ({ body }) => {
        const { email, role } = body as { email: string; role: string };
        const created = userRow({ id: "u-2", email, role });
        users.push(created);
        return ok(created, 201);
      },
    });
    const { user } = renderWithProviders(<Users />);
    await screen.findByText("admin@example.test");
    const form = addUserForm();

    await user.type(form.email, "member@example.test");
    await user.type(form.password, "short");
    expect(form.submit).toBeDisabled(); // passwords need 8+ characters
    expect(form.submit).toHaveAccessibleDescription("The password needs at least 8 characters.");
    await user.type(form.password, "-enough");
    await user.click(form.submit);

    expect(await screen.findByText("member@example.test")).toBeInTheDocument();
    expect(apiMock.POST).toHaveBeenCalledWith("/users", {
      body: { email: "member@example.test", password: "short-enough", role: "member" },
    });
    expect(form.email).toHaveValue("");
    expect(form.password).toHaveValue("");
  });

  it("says why Add user is disabled", async () => {
    mockApi({ "GET /users": ok([userRow()]) });
    renderWithProviders(<Users />);
    await screen.findByText("admin@example.test");
    const form = addUserForm();

    expect(form.submit).toBeDisabled();
    expect(form.submit).toHaveAccessibleDescription("Enter an email address.");
    expect(form.role).toHaveValue("member");
  });

  it("shows a refused list load as an error, not an empty table", async () => {
    mockApi({ "GET /users": fail(403, "admin scope required") });
    renderWithProviders(<Users />);

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Could not load users: admin scope required",
    );
  });

  it("shows why the server refused the new user", async () => {
    mockApi({
      "GET /users": ok([userRow()]),
      "POST /users": fail(409, "email already exists"),
    });
    const { user } = renderWithProviders(<Users />);
    await screen.findByText("admin@example.test");
    const form = addUserForm();

    await user.type(form.email, "admin@example.test");
    await user.type(form.password, "long-enough");
    await user.click(form.submit);

    expect(await screen.findByText("email already exists")).toBeInTheDocument();
    expect(form.email).toHaveValue("admin@example.test"); // kept for correction
  });

  it("unlinks SSO for a linked user behind a confirm, then refreshes the list", async () => {
    let linked = true;
    mockApi({
      "GET /users": () =>
        ok([
          userRow(),
          userRow({
            id: "u-2",
            email: "sso@example.test",
            role: "member",
            has_password: false,
            has_oidc: linked,
            oidc_issuer: linked ? "https://sso.example.test" : null,
          }),
        ]),
      "DELETE /users/{user_id}/oidc": () => {
        linked = false;
        return ok(userRow({ id: "u-2", email: "sso@example.test", has_oidc: false }));
      },
    });
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
    const { user } = renderWithProviders(<Users />);

    const row = (await screen.findByText("sso@example.test")).closest("tr")!;
    // Only the linked user offers the action.
    const adminRow = screen.getByText("admin@example.test").closest("tr")!;
    expect(await rowMenuItems(user, adminRow)).not.toContain("Unlink SSO…");

    await choose(user, "sso@example.test", "Unlink SSO…");
    expect(confirm).toHaveBeenCalled();
    expect(apiMock.DELETE).toHaveBeenCalledWith("/users/{user_id}/oidc", {
      params: { path: { user_id: "u-2" } },
    });
    await waitFor(() => expect(within(row).queryByText("oidc")).toBeNull());
    // Nothing left to do for them: no ⋯ menu.
    expect(within(row).queryByRole("button", { name: /^More actions/ })).toBeNull();
    confirm.mockRestore();
  });

  it("does nothing when the unlink is not confirmed", async () => {
    mockApi({ "GET /users": ok([userRow({ has_oidc: true, oidc_issuer: "https://sso.example.test" })]) });
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    const { user } = renderWithProviders(<Users />);

    await user.click(await screen.findByRole("button", { name: /^More actions for / }));
    await user.click(await screen.findByRole("menuitem", { name: "Unlink SSO…" }));
    expect(apiMock.DELETE).not.toHaveBeenCalled();
    confirm.mockRestore();
  });

  it("shows why the server refused the unlink", async () => {
    mockApi({
      "GET /users": ok([userRow({ has_oidc: true })]),
      "DELETE /users/{user_id}/oidc": fail(409, "user has no SSO link"),
    });
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
    const { user } = renderWithProviders(<Users />);

    await user.click(await screen.findByRole("button", { name: /^More actions for / }));
    await user.click(await screen.findByRole("menuitem", { name: "Unlink SSO…" }));
    expect(await screen.findByText("user has no SSO link")).toBeInTheDocument();
    confirm.mockRestore();
  });

  it("issues a reset code behind a confirm and shows it once with the address", async () => {
    let pending: string | null = null;
    mockApi({
      "GET /users": () =>
        ok([
          userRow(),
          userRow({
            id: "u-2",
            email: "member@example.test",
            role: "member",
            password_reset_expires_at: pending,
          }),
          userRow({ id: "u-3", email: "sso@example.test", has_password: false, has_oidc: true }),
        ]),
      "POST /users/{user_id}/password-reset": () => {
        pending = "2026-01-06T12:00:00Z";
        return ok(
          {
            reset_code: "K7QM-2XPA-9TDW-4HRC",
            expires_at: pending,
            reset_url: "http://localhost:8000/reset-password",
            sessions_ended: 1,
          },
          201,
        );
      },
      "DELETE /users/{user_id}/password-reset": () => {
        pending = null;
        return ok({ status: "cancelled" });
      },
    });
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
    const { user } = renderWithProviders(<Users />);

    const row = (await screen.findByText("member@example.test")).closest("tr")!;
    // No reset for an SSO-only user: they have no password.
    const ssoRow = screen.getByText("sso@example.test").closest("tr")!;
    await user.click(within(ssoRow).getByRole("button", { name: "More actions for sso@example.test" }));
    expect((await screen.findAllByRole("menuitem")).map((i) => i.textContent)).toEqual(["Unlink SSO…"]);
    await user.keyboard("{Escape}");

    await choose(user, "member@example.test", "Reset password…");
    expect(confirm.mock.calls[0][0]).toMatch(/API tokens keep working/);
    expect(apiMock.POST).toHaveBeenCalledWith("/users/{user_id}/password-reset", {
      params: { path: { user_id: "u-2" } },
    });
    const shown = await screen.findByRole("status");
    expect(shown).toHaveTextContent("Reset code for member@example.test, shown once:");
    expect(shown).toHaveTextContent("K7QM-2XPA-9TDW-4HRC");
    expect(shown).toHaveTextContent("http://localhost:8000/reset-password");
    expect(within(shown).getByRole("button", { name: "Copy code" })).toBeInTheDocument();
    expect(await within(row).findByText("reset code out")).toBeInTheDocument();

    await choose(user, "member@example.test", "Cancel reset code");
    await waitFor(() => expect(within(row).queryByText("reset code out")).toBeNull());
    expect(screen.queryByText("K7QM-2XPA-9TDW-4HRC")).toBeNull();
    confirm.mockRestore();
  });

  it("shows why the server refused a reset", async () => {
    mockApi({
      "GET /users": ok([userRow({ id: "u-2", email: "member@example.test", role: "member" })]),
      "POST /users/{user_id}/password-reset": fail(409, "member@example.test signs in only through SSO"),
    });
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
    const { user } = renderWithProviders(<Users />);

    await choose(user, "member@example.test", "Reset password…");
    expect(await screen.findByText(/signs in only through SSO/)).toBeInTheDocument();
    expect(screen.queryByText(/shown once/)).toBeNull();
    confirm.mockRestore();
  });
});
