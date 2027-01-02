import { screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { meQuery } from "../../lib/me";
import { apiMock, mockApi, ok } from "../../test/api";
import { renderWithProviders } from "../../test/render";
import { sessionOut, connectLinkOut } from "../../test/fixtures";
import SignedInDevices, { DevicesCard, afterSignOut } from "./SignedInDevices";

const device = (over: Record<string, unknown> = {}) => ({
  id: "g-1",
  client_id: "purser-linux",
  client_name: "Purser for Linux",
  device_name: "Example laptop",
  user_id: "u-1",
  user_email: "admin@example.test",
  created_at: "2026-01-05T12:00:00Z",
  last_used_at: "2026-01-05T13:00:00Z",
  is_current: false,
  ...over,
});
const browser = device({
  id: "g-2",
  client_id: "purser-web",
  client_name: "Purser web app",
  device_name: "Firefox on Linux",
  is_current: true,
});

function render(admin = false) {
  const view = renderWithProviders(<DevicesCard />);
  view.queryClient.setQueryData(meQuery.queryKey, sessionOut({
    scopes: admin ? ["read", "write", "admin"] : ["read", "write"],
  }));
  return view;
}

afterEach(() => vi.restoreAllMocks());

describe("Signed-in devices (#1330)", () => {
  it("lists each device with its app and marks this browser", async () => {
    mockApi({ "GET /oauth/grants": ok([browser, device()]) });
    render();

    expect(await screen.findByText("Example laptop")).toBeInTheDocument();
    expect(screen.getByText("Purser for Linux")).toBeInTheDocument();
    const row = screen.getByText("Firefox on Linux").closest("tr")!;
    expect(within(row).getByText("this browser")).toBeInTheDocument();
    expect(within(row).getByRole("button", { name: "Sign out" })).toBeInTheDocument();
    expect(screen.queryByRole("columnheader", { name: "User" })).not.toBeInTheDocument();
  });

  it("shows an admin whose device each is", async () => {
    mockApi({ "GET /oauth/grants": ok([device({ user_email: "member@example.test" })]) });
    render(true);

    expect(await screen.findByText("member@example.test")).toBeInTheDocument();
    await waitFor(() => expect(screen.getByRole("columnheader", { name: "User" })).toBeInTheDocument());
  });

  it.each([true, false])("says an approved app has your permissions (admin: %s)", async (admin) => {
    mockApi({ "GET /oauth/grants": ok([device()]) });
    render(admin);

    expect(await screen.findByText(/has your account permissions/)).toBeInTheDocument();
    expect(screen.getByText(/keep their original limits until you sign in again/)).toBeInTheDocument();
    const administration = /changing server settings, managing users and creating API tokens/;
    if (admin) await waitFor(() => expect(screen.getByText(administration)).toBeInTheDocument());
    else expect(screen.queryByText(administration)).not.toBeInTheDocument();
    expect(screen.queryByText(/only here, in a browser/)).not.toBeInTheDocument();
  });

  it("revokes a device after confirming", async () => {
    let rows = [browser, device()];
    mockApi({
      "GET /oauth/grants": () => ok(rows),
      "DELETE /oauth/grants/{grant_id}": () => {
        rows = [browser];
        return ok({ status: "revoked" });
      },
    });
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
    const { user } = render();

    await user.click(await screen.findByRole("button", { name: "Revoke" }));
    expect(confirm).toHaveBeenCalledWith(expect.stringContaining("Purser for Linux on Example laptop"));
    expect(apiMock.DELETE).toHaveBeenCalledWith("/oauth/grants/{grant_id}", {
      params: { path: { grant_id: "g-1" } },
    });
    await waitFor(() => expect(screen.queryByText("Example laptop")).not.toBeInTheDocument());
  });

  it("signing out this browser leaves the app", async () => {
    mockApi({
      "GET /oauth/grants": ok([browser]),
      "DELETE /oauth/grants/{grant_id}": ok({ status: "revoked" }),
    });
    vi.spyOn(window, "confirm").mockReturnValue(true);
    const go = vi.spyOn(afterSignOut, "go").mockImplementation(() => {});
    const { user } = render();

    await user.click(await screen.findByRole("button", { name: "Sign out" }));
    await waitFor(() => expect(go).toHaveBeenCalledOnce());
  });

  it("renames a device", async () => {
    mockApi({
      "GET /oauth/grants": ok([device()]),
      "PATCH /oauth/grants/{grant_id}": ok(device({ device_name: "Work laptop" })),
    });
    const { user } = render();

    await user.click(await screen.findByRole("button", { name: "Rename" }));
    const input = screen.getByLabelText("Device name");
    await user.clear(input);
    await user.type(input, "Work laptop");
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(apiMock.PATCH).toHaveBeenCalledWith("/oauth/grants/{grant_id}", {
      params: { path: { grant_id: "g-1" } },
      body: { device_name: "Work laptop" },
    });
  });
});

describe("Signed-in devices: connecting another (#1332)", () => {
  it("carries the Connect a device card under the list", async () => {
    mockApi({ "GET /oauth/grants": ok([device()]), "GET /connect": ok(connectLinkOut()) });
    renderWithProviders(<SignedInDevices />);
    expect(await screen.findByRole("heading", { name: "Connect a device" })).toBeInTheDocument();
    expect(await screen.findByText(connectLinkOut().link)).toBeInTheDocument();
    // The password form lives on Your account (#1556); this page points there.
    expect(screen.queryByLabelText("Current password")).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Your account" })).toHaveAttribute("href", "/settings/account");
  });
});
