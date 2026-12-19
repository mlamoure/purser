import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, screen, within } from "@testing-library/react";
import { renderWithProviders } from "../test/render";
import { BUILT_IN_SETS } from "../lib/holdingColumns";
import { ColumnSetDialog } from "./ColumnSetDialog";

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

function open(props: Partial<Parameters<typeof ColumnSetDialog>[0]> = {}) {
  const handlers = { onSave: vi.fn(), onDelete: vi.fn(), onClose: vi.fn() };
  const rendered = renderWithProviders(
    <ColumnSetDialog start={BUILT_IN_SETS.simple.columns} full={false} {...handlers} {...props} />,
  );
  return { ...rendered, ...handlers, dialog: within(screen.getByRole("dialog")) };
}

describe("Column set dialog (#1347, decision 372)", () => {
  it("creates a set from the chosen built-in's columns, in the order given", async () => {
    const { user, dialog, onSave } = open();
    expect(screen.getByRole("dialog", { name: "New column set" })).toBeInTheDocument();
    expect(dialog.queryByRole("button", { name: "Delete" })).toBeNull();
    await user.type(dialog.getByLabelText("Name"), "  Income  ");
    await user.click(dialog.getByRole("checkbox", { name: "Shares" }));
    await user.click(dialog.getByRole("checkbox", { name: /Paid out/ }));
    await user.click(dialog.getByRole("button", { name: "Move Paid out up" }));
    await user.click(dialog.getByRole("button", { name: "Move Paid out up" }));
    await user.click(dialog.getByRole("button", { name: "Move Price down" }));
    expect(dialog.getByRole("button", { name: "Move Price up" })).toBeEnabled();
    await user.click(dialog.getByRole("button", { name: "Save" }));
    expect(onSave).toHaveBeenCalledWith({
      id: expect.stringMatching(/^set-[0-9a-f]{16}$/), name: "Income",
      columns: ["value", "price", "paid_out", "total_gain", "weight"],
    });
  });

  it("renames and reorders a saved set under its own id, and deletes it", async () => {
    const set = { id: "set-1", name: "Income", columns: ["value", "paid_out"] as const };
    const { user, dialog, onSave, onDelete } = open({ set: { ...set, columns: [...set.columns] } });
    expect(screen.getByRole("dialog", { name: "Edit column set" })).toBeInTheDocument();
    expect(dialog.getByRole("button", { name: "Move Value up" })).toBeDisabled();
    expect(dialog.getByRole("button", { name: "Move Paid out down" })).toBeDisabled();
    await user.clear(dialog.getByLabelText("Name"));
    await user.type(dialog.getByLabelText("Name"), "Paid");
    await user.click(dialog.getByRole("button", { name: "Move Paid out up" }));
    await user.click(dialog.getByRole("button", { name: "Save" }));
    expect(onSave).toHaveBeenCalledWith({ id: "set-1", name: "Paid", columns: ["paid_out", "value"] });
    await user.click(dialog.getByRole("button", { name: "Delete" }));
    expect(onDelete).toHaveBeenCalledWith("set-1");
  });

  it("keeps Value in every set, and says so", () => {
    const { dialog } = open();
    const value = dialog.getByRole("checkbox", { name: "Value" });
    expect(value).toBeChecked();
    expect(value).toBeDisabled();
    expect(value).toHaveAccessibleDescription("always shown");
  });

  it("asks for a name before saving", async () => {
    const { user, dialog } = open();
    expect(screen.getByRole("status")).toHaveTextContent("Name the set to save it.");
    await user.type(dialog.getByLabelText("Name"), "Mine");
    expect(screen.getByRole("status")).toHaveTextContent("5 columns.");
  });

  it("says where a moved column went and keeps focus on an arrow that can still move it", async () => {
    const { user, dialog } = open();
    await user.click(dialog.getByRole("button", { name: "Move Shares down" }));
    expect(screen.getByRole("status")).toHaveTextContent("Shares moved to 2 of 5");
    expect(dialog.getByRole("button", { name: "Move Shares down" })).toHaveFocus();
    // Back to the top: its up arrow is off, so focus goes to its down arrow.
    await user.click(dialog.getByRole("button", { name: "Move Shares up" }));
    expect(screen.getByRole("status")).toHaveTextContent("Shares moved to 1 of 5");
    expect(dialog.getByRole("button", { name: "Move Shares up" })).toBeDisabled();
    expect(dialog.getByRole("button", { name: "Move Shares down" })).toHaveFocus();
    // The arrows are 44 pixels square, for a finger.
    expect(dialog.getByRole("button", { name: "Move Shares down" })).toHaveClass("size-11");
  });

  it("saves only two to eight columns, with a name", async () => {
    const { user, dialog, onSave } = open({ start: ["value", "shares"] });
    const save = dialog.getByRole("button", { name: "Save" });
    expect(save).toBeDisabled();
    await user.type(dialog.getByLabelText("Name"), "Few");
    expect(save).toBeEnabled();
    await user.click(dialog.getByRole("checkbox", { name: "Shares" }));
    expect(save).toBeDisabled();
    expect(screen.getByRole("status")).toHaveTextContent("Choose 2 to 8 columns; 1 chosen.");
    for (const name of ["Shares", "Price", "Price date", "Cost basis", "Total gain", "Total gain %", "Weight"]) {
      await user.click(dialog.getByRole("checkbox", { name }));
    }
    expect(save).toBeEnabled();
    await user.click(dialog.getByRole("checkbox", { name: "Lots" }));
    expect(screen.getByRole("status")).toHaveTextContent("Choose 2 to 8 columns; 9 chosen.");
    expect(save).toBeDisabled();
    await user.click(save);
    expect(onSave).not.toHaveBeenCalled();
  });

  it("adds no thirteenth set, and still edits a saved one", async () => {
    const { dialog, unmount } = open({ full: true });
    expect(dialog.getByRole("button", { name: "Save" })).toBeDisabled();
    expect(screen.getByRole("status")).toHaveTextContent("This browser keeps 12 column sets; delete one to add another.");
    unmount();
    const edit = open({ full: true, set: { id: "set-1", name: "Income", columns: ["value", "paid_out"] } });
    expect(edit.dialog.getByRole("button", { name: "Save" })).toBeEnabled();
  });

  it("closes", async () => {
    const { user, dialog, onClose } = open();
    await user.click(dialog.getByRole("button", { name: "Close" }));
    expect(onClose).toHaveBeenCalled();
  });
});
