import { screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { apiMock, fail, mockApi, ok } from "../test/api";
import { renderWithProviders } from "../test/render";
import Authorize, { navigation } from "./Authorize";

const REQUEST = {
  request_id: "example-request",
  client_id: "purser-linux",
  client_name: "Purser for Linux",
  device_name: "Example laptop",
  user_email: "admin@example.test",
};

afterEach(() => vi.restoreAllMocks());

describe("Authorize (#1330)", () => {
  it("asks in one line and sends the browser to the app with its code", async () => {
    const assign = vi.spyOn(navigation, "assign").mockImplementation(() => {});
    const target = "http://127.0.0.1:53682/callback?code=c&state=s&iss=http%3A%2F%2Fpurser";
    mockApi({
      "GET /oauth/authorize/request": ok(REQUEST),
      "POST /oauth/authorize/request": ok({ redirect_to: target }),
    });
    const { user } = renderWithProviders(<Authorize onSignOut={vi.fn()} />);

    expect(await screen.findByText(/will act as you/)).toHaveTextContent(
      "Purser for Linux on Example laptop will act as you.",
    );
    expect(screen.getByText(/device you trust/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Allow" }));
    expect(apiMock.POST).toHaveBeenCalledWith("/oauth/authorize/request", { body: { allow: true, approve_role_for: REQUEST.request_id } });
    await waitFor(() => expect(assign).toHaveBeenCalledWith(target));
    expect(screen.getByText(/return to the app/)).toBeInTheDocument();
  });

  it("refuses with Cancel", async () => {
    const assign = vi.spyOn(navigation, "assign").mockImplementation(() => {});
    mockApi({
      "GET /oauth/authorize/request": ok(REQUEST),
      "POST /oauth/authorize/request": ok({ redirect_to: "http://127.0.0.1:1/callback?error=access_denied" }),
    });
    const { user } = renderWithProviders(<Authorize onSignOut={vi.fn()} />);

    await user.click(await screen.findByRole("button", { name: "Cancel" }));
    expect(apiMock.POST).toHaveBeenCalledWith("/oauth/authorize/request", { body: { allow: false } });
    await waitFor(() => expect(assign).toHaveBeenCalledOnce());
  });

  it("says when no request is waiting", async () => {
    mockApi({ "GET /oauth/authorize/request": fail(404, "no sign-in request is waiting") });
    renderWithProviders(<Authorize onSignOut={vi.fn()} />);

    expect(await screen.findByText(/Start again from\s+the app/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Allow" })).not.toBeInTheDocument();
  });

  it("signs out to use another account", async () => {
    mockApi({
      "GET /oauth/authorize/request": ok(REQUEST),
      "POST /auth/logout": ok({ status: "logged out" }),
    });
    const onSignOut = vi.fn();
    const { user } = renderWithProviders(<Authorize onSignOut={onSignOut} />);

    await user.click(await screen.findByRole("button", { name: "Use another account" }));
    await waitFor(() => expect(onSignOut).toHaveBeenCalledOnce());
  });
});
