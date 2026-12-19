import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, screen, waitFor } from "@testing-library/react";
import { apiMock, fail, mockApi, ok } from "../../test/api";
import { renderWithProviders } from "../../test/render";
import { TargetDialog } from "./TargetDialog";

let restore: () => void;

beforeEach(() => {
  // jsdom has the dialog element, with no top-layer methods.
  const prototype = HTMLDialogElement.prototype;
  Object.defineProperties(prototype, {
    showModal: { configurable: true, value(this: HTMLDialogElement) { this.open = true; } },
    close: { configurable: true, value(this: HTMLDialogElement) { this.open = false; } },
  });
  restore = () => {
    Reflect.deleteProperty(prototype, "showModal");
    Reflect.deleteProperty(prototype, "close");
  };
});

afterEach(() => {
  cleanup();
  restore();
});

const puts = () => apiMock.PUT.mock.calls.filter(([path]) => path === "/investments/allocation/target").map(([, init]) => init?.body);
const SAVED = { account_id: null, group: null, mix: null, origin: null, updated_at: null };

describe("Target dialog (#1347, decision 373)", () => {
  it("totals the shares as strings, exactly, and saves them as typed", async () => {
    mockApi({ "PUT /investments/allocation/target": ok(SAVED) });
    const onClose = vi.fn();
    const { user, queryClient } = renderWithProviders(
      <TargetDialog scope={{}} scopeName="All accounts" stored={null} onClose={onClose} />,
    );
    const invalidate = vi.spyOn(queryClient, "invalidateQueries");
    expect(screen.getByRole("dialog", { name: "Target for All accounts" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Clear target" })).toBeNull();
    await user.type(screen.getByLabelText("US stocks"), "33.3333");
    await user.type(screen.getByLabelText("International stocks"), "33.3333");
    await user.type(screen.getByLabelText("Bonds"), "33.3334");
    expect(screen.getByRole("status")).toHaveTextContent(/^Total100.0%$/);
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(puts()).toEqual([{ mix: { us_stocks: "33.3333", international_stocks: "33.3333", bonds: "33.3334" } }]);
    expect(invalidate.mock.calls.map(([filters]) => filters?.queryKey)).toEqual([["allocation"]]);
  });

  it("says when the total is off and shows the server's refusal", async () => {
    mockApi({ "PUT /investments/allocation/target": fail(422, "the shares add up to 98.5%, not 100%") });
    const onClose = vi.fn();
    const { user } = renderWithProviders(
      <TargetDialog scope={{ group: "brokerage" }} scopeName="Brokerage" stored={null} onClose={onClose} />,
    );
    await user.type(screen.getByLabelText("US stocks"), "60");
    await user.type(screen.getByLabelText("Bonds"), "38.5");
    expect(screen.getByRole("status")).toHaveTextContent("98.5%, not 100%");
    // Whether it adds up is the server's to say: Save stays enabled.
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByText("the shares add up to 98.5%, not 100%")).toBeInTheDocument();
    expect(onClose).not.toHaveBeenCalled();
    expect(puts()).toEqual([{ group: "brokerage", mix: { us_stocks: "60", bonds: "38.5" } }]);
  });

  it("starts from the stored target, and Clear target removes it", async () => {
    mockApi({ "PUT /investments/allocation/target": ok(SAVED) });
    const onClose = vi.fn();
    const { user } = renderWithProviders(
      <TargetDialog scope={{ account: "a-9" }} scopeName="Index Brokerage"
        stored={{ us_stocks: "60.0000", bonds: "40.0000" }} onClose={onClose} />,
    );
    expect(screen.getByLabelText("US stocks")).toHaveValue("60");
    expect(screen.getByLabelText("Bonds")).toHaveValue("40");
    expect(screen.getByLabelText("Cash")).toHaveValue("");
    await user.click(screen.getByRole("button", { name: "Clear target" }));
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(puts()).toEqual([{ account_id: "a-9", mix: null }]);
  });
});
