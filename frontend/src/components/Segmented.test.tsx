import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { Segmented } from "./Segmented";

const OPTIONS = [
  { value: "month", label: "Month" },
  { value: "year", label: "Year" },
] as const;

describe("Segmented (#818)", () => {
  it("is a named group of buttons with the chosen one pressed", async () => {
    const onChange = vi.fn();
    render(<Segmented label="View" options={OPTIONS} value="month" onChange={onChange} />);
    const group = screen.getByRole("group", { name: "View" });
    expect(within(group).getByRole("button", { name: "Month" })).toHaveAttribute("aria-pressed", "true");
    expect(within(group).getByRole("button", { name: "Year" })).toHaveAttribute("aria-pressed", "false");

    await userEvent.click(within(group).getByRole("button", { name: "Year" }));
    expect(onChange).toHaveBeenCalledWith("year");
  });

  it("is reached and chosen from the keyboard", async () => {
    const onChange = vi.fn();
    render(<Segmented label="View" options={OPTIONS} value="month" onChange={onChange} />);
    await userEvent.tab();
    await userEvent.tab();
    expect(screen.getByRole("button", { name: "Year" })).toHaveFocus();
    await userEvent.keyboard("{Enter}");
    expect(onChange).toHaveBeenCalledWith("year");
  });
});
