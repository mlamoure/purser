import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it } from "vitest";
import { apiMock, fail, mockApi, ok } from "../../test/api";
import { renderWithProviders } from "../../test/render";
import Payees from "./Payees";

it("explains the shared change, saves explicitly, and restores the original spelling", async () => {
  const user = userEvent.setup();
  const original = { id: "id", payee: "Bay & Pine Supply", aliases: 2, corrected: false };
  const corrected = { ...original, payee: "BayPine Supply", corrected: true };
  let item = original;
  mockApi({
    "GET /payees/manage": () => ok([item]),
    "PATCH /payees/{payee_id}/display-name": ({ body }) => {
      item = (body as { payee: string | null }).payee === null ? original : corrected;
      return ok(item);
    },
  });

  renderWithProviders(<Payees />);
  await user.type(screen.getByLabelText("Find a payee"), "pine");
  await user.click(screen.getByRole("button", { name: "Search" }));
  await waitFor(() => expect(apiMock.GET).toHaveBeenCalledWith("/payees/manage", {
    params: { query: { q: "pine" } },
  }));
  await user.click(await screen.findByRole("button", { name: "Edit display name for Bay & Pine Supply" }));
  expect(screen.getByText(/past and future transactions and schedules/)).toBeVisible();
  const name = screen.getByLabelText("Display name");
  await user.clear(name);
  await user.type(name, corrected.payee);
  expect(apiMock.PATCH).not.toHaveBeenCalled();
  await user.click(screen.getByRole("button", { name: "Save display name" }));
  expect(apiMock.PATCH).toHaveBeenLastCalledWith("/payees/{payee_id}/display-name", {
    params: { path: { payee_id: "id" } },
    body: { expected: original.payee, payee: corrected.payee },
  });
  await user.click(await screen.findByRole("button", { name: "Edit display name for BayPine Supply" }));
  await user.click(screen.getByRole("button", { name: "Restore original name" }));
  expect(apiMock.PATCH).toHaveBeenLastCalledWith("/payees/{payee_id}/display-name", {
    params: { path: { payee_id: "id" } },
    body: { expected: corrected.payee, payee: null },
  });
  expect(await screen.findByRole("button", { name: "Edit display name for Bay & Pine Supply" })).toBeVisible();
});

it("shows a name collision in the editor", async () => {
  const user = userEvent.setup();
  mockApi({
    "GET /payees/manage": ok([{ id: "id", payee: "Bay Pine", aliases: 0, corrected: false }]),
    "PATCH /payees/{payee_id}/display-name": fail(409, "Another payee already uses that name."),
  });
  renderWithProviders(<Payees />);
  await user.click(await screen.findByRole("button", { name: "Edit display name for Bay Pine" }));
  await user.type(screen.getByLabelText("Display name"), " Market");
  await user.click(screen.getByRole("button", { name: "Save display name" }));
  expect(await screen.findByText("Another payee already uses that name.")).toBeVisible();
});
