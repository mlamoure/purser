import { sessionOut } from "../../test/fixtures";
import { screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { components } from "../../api/schema";
import { apiMock, fail, mockApi, ok } from "../../test/api";
import { renderWithProviders } from "../../test/render";
import { useLocation } from "react-router-dom";
import { meQuery } from "../../lib/me";
import Users from "./Users";

import { rowMenuItems } from "../../test/rowMenu";
import { focusTip } from "../../test/tooltip";
/** Choose `item` from the ⋯ menu of the row named `name` (#1498). */
async function choose(user: ReturnType<typeof renderWithProviders>["user"], name: string, item: string) {
  await user.click(await screen.findByRole("button", { name: `More actions for ${name}` }));
  await user.click(await screen.findByRole("menuitem", { name: item }));
}


type UserOut = components["schemas"]["UserOut"];

const CODE = {
  reset_code: "K7QM-2XPA-9TDW-4HRC",
  expires_at: new Date(Date.now() + 86_400_000).toISOString(),
  reset_url: "http://localhost:8000/reset-password",
};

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

/** The router's current path, for asserting where an action lands. */
function Where() {
  return <output data-testid="where">{useLocation().pathname}</output>;
}

function addUserForm() {
  return {
    email: screen.getByLabelText("Email"),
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

  it("adds a user and shows the code they choose their password with", async () => {
    const users = [userRow()];
    mockApi({
      "GET /users": () => ok([...users]),
      "POST /users": ({ body }) => {
        const { email, role } = body as { email: string; role: string };
        users.push(userRow({ id: "u-2", email, role, password_reset_expires_at: CODE.expires_at }));
        return ok({ ...userRow({ id: "u-2", email, role }), ...CODE }, 201);
      },
    });
    const { user } = renderWithProviders(<Users />);
    await screen.findByText("admin@example.test");
    // Nobody but the person chooses a password (#1556).
    expect(screen.queryByLabelText(/password/i)).not.toBeInTheDocument();
    const form = addUserForm();

    await user.type(form.email, "member@example.test");
    await user.click(form.submit);

    const shown = await screen.findByRole("status");
    expect(apiMock.POST).toHaveBeenCalledWith("/users", {
      body: { email: "member@example.test", role: "member", sso_only: false },
    });
    expect(shown).toHaveTextContent("One-time code for member@example.test, shown once:");
    expect(shown).toHaveTextContent(CODE.reset_code);
    expect(shown).toHaveTextContent("They have no password until they use this code.");
    expect(shown).toHaveTextContent(`Give them this code and this address: ${CODE.reset_url}`);
    expect(shown).not.toHaveTextContent(/old password/);
    expect(form.email).toHaveValue("");

    const row = (await screen.findByRole("cell", { name: "member@example.test" })).closest("tr")!;
    expect(within(row).getByText("code not used yet")).toBeInTheDocument();
    expect(within(row).queryByText("password")).not.toBeInTheDocument();

    await user.click(within(shown).getByRole("button", { name: "Done" }));
    expect(screen.queryByText(CODE.reset_code)).not.toBeInTheDocument();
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

  it("resets a password behind a confirm and shows the code once with the address", async () => {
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
        pending = CODE.expires_at;
        return ok({ ...CODE, sessions_ended: 1 }, 201);
      },
    });
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
    const { user } = renderWithProviders(<Users />);

    const row = (await screen.findByText("member@example.test")).closest("tr")!;
    // No reset for an SSO-only user: they have no password.
    const ssoRow = screen.getByText("sso@example.test").closest("tr")!;
    expect(await rowMenuItems(user, ssoRow)).toEqual(["Unlink SSO…"]);

    await choose(user, "member@example.test", "Reset password…");
    expect(confirm.mock.calls[0][0]).toMatch(/old password stops working and they are signed out everywhere/);
    expect(confirm.mock.calls[0][0]).toMatch(/API tokens keep working/);
    expect(apiMock.POST).toHaveBeenCalledWith("/users/{user_id}/password-reset", {
      params: { path: { user_id: "u-2" } },
    });
    const shown = await screen.findByRole("status");
    expect(shown).toHaveTextContent("One-time code for member@example.test, shown once:");
    expect(shown).toHaveTextContent(CODE.reset_code);
    expect(shown).toHaveTextContent(
      "Their old password no longer works, and they were signed out everywhere.",
    );
    expect(shown).toHaveTextContent(`Give them this code and this address: ${CODE.reset_url}`);
    expect(within(shown).getByRole("button", { name: "Copy code" })).toBeInTheDocument();
    expect(await within(row).findByText("code not used yet")).toBeInTheDocument();
    // A code is replaced by another, never cancelled (#1556).
    expect(await rowMenuItems(user, row)).toEqual(["Reset password…"]);
    confirm.mockRestore();
  });

  it("says a code expired unused, and leads to a new one", async () => {
    mockApi({
      "GET /users": ok([
        userRow(),
        userRow({
          id: "u-2",
          email: "member@example.test",
          role: "member",
          password_reset_expires_at: new Date(Date.now() - 60_000).toISOString(),
        }),
      ]),
    });
    const { user } = renderWithProviders(<Users />);
    const row = (await screen.findByText("member@example.test")).closest("tr")!;
    const badge = within(row).getByText("code expired");
    expect(within(row).queryByText("password")).not.toBeInTheDocument();
    expect(within(row).queryByText("code not used yet")).not.toBeInTheDocument();
    expect(await focusTip(badge)).toHaveTextContent(
      "Their last one-time code expired unused. If they cannot sign in, choose Reset password… for a new one.",
    );
    expect(await rowMenuItems(user, row)).toEqual(["Reset password…"]);
  });

  it("leads your own row to Change password, never to a reset", async () => {
    mockApi({ "GET /users": ok([userRow(), userRow({ id: "u-2", email: "member@example.test" })]) });
    const { user, queryClient } = renderWithProviders(
      <>
        <Users />
        <Where />
      </>,
    );
    queryClient.setQueryData(meQuery.queryKey, sessionOut());

    const own = (await screen.findByText("admin@example.test")).closest("tr")!;
    await waitFor(async () => expect(await rowMenuItems(user, own)).toEqual(["Change password…"]));
    await choose(user, "admin@example.test", "Change password…");
    expect(screen.getByTestId("where")).toHaveTextContent("/settings/account");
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

  describe("disabling and enabling (#1711)", () => {
    const me = sessionOut();

    /** The page as the signed-in admin sees it, beside one other person. The
     * confirmation is accepted; its words are what `confirm` was given. */
    function open(person: Partial<UserOut>, routes: Parameters<typeof mockApi>[0] = {}) {
      const other = userRow({ id: "u-2", email: "alex@example.test", role: "member", api_tokens: [], ...person });
      mockApi({ "GET /users": () => ok([userRow({ api_tokens: ["mine"] }), { ...other }]), ...routes });
      const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
      const view = renderWithProviders(<Users />);
      view.queryClient.setQueryData(meQuery.queryKey, me);
      return { ...view, other, confirm, asked: () => confirm.mock.calls[0][0] };
    }
    const row = async () => (await screen.findByRole("cell", { name: "alex@example.test" })).closest("tr")!;

    afterEach(() => vi.restoreAllMocks());

    it("disables a member and shows the state in place of the ways in", async () => {
      const { user, other, asked } = open(
        { has_oidc: true },
        {
          "POST /users/{user_id}/disable": () => {
            other.disabled_at = "2026-12-27T15:00:00Z";
            return ok(other);
          },
        },
      );
      await choose(user, "alex@example.test", "Disable…");
      expect(asked()).toBe(
        "Disable alex@example.test? They are signed out everywhere, at once, and cannot sign in until you enable them again. Everything they entered stays.\n\n" +
          "An API token an administrator gave them keeps working. The administrator who created it can revoke it in Settings, Agents & API.",
      );
      expect(apiMock.POST).toHaveBeenCalledWith("/users/{user_id}/disable", { params: { path: { user_id: "u-2" } } });
      const badge = await within(await row()).findByText("disabled");
      expect(await focusTip(badge)).toHaveTextContent("Disabled on Dec 27, 2026. They cannot sign in.");
      expect(within(await row()).queryByText("password")).toBeNull();
      expect(within(await row()).queryByText("oidc")).toBeNull();
      expect(await rowMenuItems(user, await row())).toEqual(["Enable…"]);
    });

    it("names an administrator's API tokens, and what keeps going", async () => {
      const { user, asked } = open(
        { role: "admin", api_tokens: ["my-agent", "budget-script"] },
        { "POST /users/{user_id}/disable": ok(userRow()) },
      );
      await choose(user, "alex@example.test", "Disable…");
      expect(asked()).toBe(
        "Disable alex@example.test? They are signed out everywhere, at once, and cannot sign in until you enable them again. Everything they entered stays.\n\n" +
          "These API tokens stop working for good, with the agents and scripts that use them: my-agent, budget-script. To keep one running, first create a new token for it under your own account.\n\n" +
          "Webhooks they set up keep sending. Check them in Settings.",
      );
    });

    it("does nothing when the question is declined, and offers no Disable on your own row", async () => {
      const { user, confirm } = open({});
      confirm.mockReturnValue(false);
      await choose(user, "alex@example.test", "Disable…");
      expect(apiMock.POST).not.toHaveBeenCalled();
      const own = screen.getByText("admin@example.test").closest("tr")!;
      expect(await rowMenuItems(user, own)).toEqual(["Change password…"]);
    });

    it("enables with a code to hand over", async () => {
      const { user, other, asked } = open(
        { disabled_at: "2026-12-27T15:00:00Z" },
        {
          "POST /users/{user_id}/enable": () => {
            other.disabled_at = null;
            other.password_reset_expires_at = CODE.expires_at;
            return ok({ ...other, ...CODE });
          },
        },
      );
      await choose(user, "alex@example.test", "Enable…");
      expect(asked()).toBe(
        "Enable alex@example.test? They can sign in again. You get a one-time code to give them, and they choose a new password with it.",
      );
      const shown = await screen.findByRole("status");
      expect(shown).toHaveTextContent("One-time code for alex@example.test, shown once:");
      expect(shown).toHaveTextContent(CODE.reset_code);
      expect(shown).toHaveTextContent(
        `They choose a new password with this code. Give them this code and this address: ${CODE.reset_url}`,
      );
      expect(shown).not.toHaveTextContent(/Single sign-on/);
      expect(await within(await row()).findByText("code not used yet")).toBeInTheDocument();
    });

    it("says single sign-on works without the code, and that old tokens stay revoked", async () => {
      const { user, other, asked } = open(
        { role: "admin", has_oidc: true, disabled_at: "2026-12-27T15:00:00Z" },
        { "POST /users/{user_id}/enable": () => ok({ ...other, disabled_at: null, ...CODE }) },
      );
      await choose(user, "alex@example.test", "Enable…");
      expect(asked()).toBe(
        "Enable alex@example.test? They can sign in again. You get a one-time code to give them, and they choose a new password with it. Single sign-on works without the code. Their old API tokens stay revoked.",
      );
      expect(await screen.findByRole("status")).toHaveTextContent(
        "They choose a new password with this code. Single sign-on works without the code. Give them",
      );
    });

    it("enables someone who only uses single sign-on, with no code", async () => {
      const { user, other, asked } = open(
        { has_password: false, has_oidc: true, disabled_at: "2026-12-27T15:00:00Z" },
        {
          "POST /users/{user_id}/enable": () => {
            other.disabled_at = null;
            return ok({ ...other, reset_code: null, expires_at: null, reset_url: null });
          },
        },
      );
      await choose(user, "alex@example.test", "Enable…");
      expect(asked()).toBe("Enable alex@example.test? They can sign in again with single sign-on.");
      expect(await within(await row()).findByText("oidc")).toBeInTheDocument();
      expect(screen.queryByRole("status")).toBeNull();
    });

    it("shows why the server refused, as while a code from the server is outstanding", async () => {
      const why = "A reset of alex@example.test was started on the server Purser runs on";
      const { user } = open(
        { disabled_at: "2026-12-27T15:00:00Z" },
        { "POST /users/{user_id}/enable": fail(409, why) },
      );
      await choose(user, "alex@example.test", "Enable…");
      expect(await screen.findByText(why)).toBeInTheDocument();
      expect(within(await row()).getByText("disabled")).toBeInTheDocument();
    });

    it("takes away a code on show for someone who is then disabled", async () => {
      const { user, other } = open(
        {},
        {
          "POST /users/{user_id}/password-reset": ok({ ...CODE, sessions_ended: 0 }, 201),
          "POST /users/{user_id}/disable": () => ok(other),
        },
      );
      await choose(user, "alex@example.test", "Reset password…");
      expect(await screen.findByRole("status")).toHaveTextContent(CODE.reset_code);
      await choose(user, "alex@example.test", "Disable…");
      await waitFor(() => expect(screen.queryByText(CODE.reset_code)).toBeNull());
    });
  });
});
