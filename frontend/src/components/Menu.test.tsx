import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { Menu, MenuContent, MenuItem, MenuLabel, MenuSeparator, MenuTrigger } from "./Menu";
import { Button } from "./ui";

function AccountOptions({ onRename, onClose }: { onRename: () => void; onClose: () => void }) {
  return (
    <Menu>
      <MenuTrigger asChild>
        <Button variant="outline">Account options</Button>
      </MenuTrigger>
      <MenuContent>
        <MenuLabel>Everyday Checking</MenuLabel>
        <MenuItem onSelect={onRename}>Rename</MenuItem>
        <MenuSeparator />
        <MenuItem destructive onSelect={onClose}>
          Close account
        </MenuItem>
        <MenuItem disabled>Merge (soon)</MenuItem>
      </MenuContent>
    </Menu>
  );
}

describe("Menu (#818)", () => {
  it("opens from its button and runs the chosen item", async () => {
    const onRename = vi.fn();
    const user = userEvent.setup();
    render(<AccountOptions onRename={onRename} onClose={vi.fn()} />);
    const trigger = screen.getByRole("button", { name: "Account options" });
    expect(trigger).toHaveAttribute("aria-haspopup", "menu");
    expect(trigger).toHaveAttribute("aria-expanded", "false");

    await user.click(trigger);
    expect(screen.getByRole("menu")).toBeInTheDocument();
    expect(trigger).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByRole("menuitem", { name: "Close account" })).toHaveClass("text-destructive");
    expect(screen.getByRole("menuitem", { name: "Merge (soon)" })).toHaveAttribute("aria-disabled", "true");

    await user.click(screen.getByRole("menuitem", { name: "Rename" }));
    expect(onRename).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("menu")).not.toBeInTheDocument();
  });

  it("works from the keyboard and closes on Escape, focus back on its button", async () => {
    const onClose = vi.fn();
    const user = userEvent.setup();
    render(<AccountOptions onRename={vi.fn()} onClose={onClose} />);
    const trigger = screen.getByRole("button", { name: "Account options" });
    trigger.focus();
    await user.keyboard("{Enter}");
    expect(screen.getByRole("menu")).toBeInTheDocument();
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("menu")).not.toBeInTheDocument();
    expect(trigger).toHaveFocus();

    await user.keyboard("{ArrowDown}");
    await user.keyboard("{ArrowDown}");
    expect(screen.getByRole("menuitem", { name: "Close account" })).toHaveFocus();
    await user.keyboard("{Enter}");
    expect(onClose).toHaveBeenCalledTimes(1);
  });
});
