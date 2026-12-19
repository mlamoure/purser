import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, screen, waitFor } from "@testing-library/react";
import { apiMock, fail, mockApi, ok } from "../../test/api";
import { renderWithProviders } from "../../test/render";
import { ClassifyDialog } from "./ClassifyDialog";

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
  // Unmount while the stubs still stand: the dialog closes on unmount.
  cleanup();
  restore();
});

const puts = () => apiMock.PUT.mock.calls.filter(([path]) => path === "/investments/allocation/mix").map(([, init]) => init?.body);

describe("Classify dialog (#1345)", () => {
  it("sets all of one class in one click and refreshes the reads a mix shows in", async () => {
    mockApi({ "PUT /investments/allocation/mix": ok({ symbol: "SYNTF", mix: { bonds: "100" }, origin: "manual" }) });
    const onClose = vi.fn();
    const { user, queryClient } = renderWithProviders(
      <ClassifyDialog symbol="SYNTF" name="Example Bond Fund" stored={null} onClose={onClose} />,
    );
    const invalidate = vi.spyOn(queryClient, "invalidateQueries");
    const dialog = screen.getByRole("dialog", { name: "What does SYNTF hold?" });
    expect(dialog).toHaveTextContent("Example Bond Fund");
    expect(screen.queryByRole("button", { name: "Clear" })).toBeNull();
    for (const label of ["All US stocks", "All international stocks", "All bonds", "All cash"]) {
      expect(screen.getByRole("button", { name: label })).toBeInTheDocument();
    }
    await user.click(screen.getByRole("button", { name: "All bonds" }));
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(puts()).toEqual([{ symbol: "SYNTF", mix: { bonds: "100" } }]);
    const keys = invalidate.mock.calls.map(([filters]) => filters?.queryKey);
    expect(keys).toEqual([["holdings-portfolio"], ["allocation"], ["allocation-history"]]);
  });

  it("keeps a blend as typed strings and totals it exactly", async () => {
    mockApi({ "PUT /investments/allocation/mix": ok({ symbol: "SYNTD", mix: {}, origin: "manual" }) });
    const onClose = vi.fn();
    const { user } = renderWithProviders(<ClassifyDialog symbol="SYNTD" stored={null} onClose={onClose} />);
    await user.click(screen.getByRole("button", { name: "A blend…" }));
    await user.type(screen.getByLabelText("US stocks"), "54.1");
    await user.type(screen.getByLabelText("International stocks"), "35.9");
    await user.type(screen.getByLabelText("Bonds"), "9.0001");
    await user.type(screen.getByLabelText("Cash"), "0.9999");
    expect(screen.getByRole("status")).toHaveTextContent(/^Total100%$/);
    expect(screen.getByText("100%")).not.toHaveClass("text-warning");
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(puts()).toEqual([{
      symbol: "SYNTD",
      mix: { us_stocks: "54.1", international_stocks: "35.9", bonds: "9.0001", cash: "0.9999" },
    }]);
  });

  it("saves only when every share parses, and shows the server's refusal", async () => {
    mockApi({ "PUT /investments/allocation/mix": fail(422, "the shares add up to 98.5%, not 100%") });
    const onClose = vi.fn();
    const { user } = renderWithProviders(<ClassifyDialog symbol="SYNTD" stored={null} onClose={onClose} />);
    await user.click(screen.getByRole("button", { name: "A blend…" }));
    const save = screen.getByRole("button", { name: "Save" });
    expect(save).toBeDisabled();
    await user.type(screen.getByLabelText("US stocks"), "abc");
    expect(save).toBeDisabled();
    await user.clear(screen.getByLabelText("US stocks"));
    await user.type(screen.getByLabelText("US stocks"), "98.5");
    // Off 100 is a hint in the warning colour; Save stays, the server decides.
    expect(screen.getByRole("status")).toHaveTextContent("Total98.5%, not 100%");
    expect(screen.getByText("98.5%, not 100%")).toHaveClass("text-warning");
    expect(save).toBeEnabled();
    await user.click(save);
    expect(await screen.findByRole("alert")).toHaveTextContent("the shares add up to 98.5%, not 100%");
    expect(onClose).not.toHaveBeenCalled();
  });

  it("opens a stored blend in its shares, and Clear removes it", async () => {
    mockApi({ "PUT /investments/allocation/mix": ok({ symbol: "SYNTD", mix: null, origin: null }) });
    const onClose = vi.fn();
    const { user } = renderWithProviders(
      <ClassifyDialog symbol="SYNTD" stored={{ us_stocks: "54.0000", bonds: "46.0000" }} onClose={onClose} />,
    );
    expect(screen.getByLabelText("US stocks")).toHaveValue("54");
    expect(screen.getByLabelText("Bonds")).toHaveValue("46");
    expect(screen.getByLabelText("Crypto")).toHaveValue("");
    await user.click(screen.getByRole("button", { name: "Clear" }));
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(puts()).toEqual([{ symbol: "SYNTD", mix: null }]);
  });
});
