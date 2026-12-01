import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { StatTile } from "./StatTile";

describe("StatTile (#818)", () => {
  it("shows a label, a figure and a line under it", () => {
    render(<StatTile label="Left over" value="+$2,612.20" hint="this month" tone="positive" />);
    expect(screen.getByText("Left over")).toHaveClass("text-xs", "text-muted-foreground");
    const figure = screen.getByText("+$2,612.20");
    expect(figure).toHaveClass("font-semibold", "text-success");
    expect(figure).not.toHaveClass("font-mono");
    expect(screen.getByText("this month")).toBeInTheDocument();
  });

  it("colors a negative figure with the destructive token and omits a missing hint", () => {
    const { container } = render(<StatTile label="Liabilities" value="-$306,672.01" tone="negative" />);
    expect(screen.getByText("-$306,672.01")).toHaveClass("text-destructive");
    expect(container.firstElementChild?.children).toHaveLength(2);
  });
});
