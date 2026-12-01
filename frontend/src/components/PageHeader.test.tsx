import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { PageHeader } from "./PageHeader";

describe("PageHeader (#818)", () => {
  it("names the page in its one h1, with a subtitle and actions", () => {
    render(<PageHeader title="Overview" subtitle="Sunday, November 29, 2026" actions={<button type="button">Sync now</button>} />);
    const heading = screen.getByRole("heading", { level: 1, name: "Overview" });
    expect(heading).toHaveClass("text-2xl", "font-semibold", "tracking-tight");
    expect(screen.getByText("Sunday, November 29, 2026")).toHaveClass("text-muted-foreground");
    expect(screen.getByRole("button", { name: "Sync now" })).toBeInTheDocument();
  });

  it("leaves out what it is not given", () => {
    const { container } = render(<PageHeader title="Budgets" />);
    expect(container.querySelector("header")?.children).toHaveLength(1);
    expect(container.querySelectorAll("p")).toHaveLength(0);
  });
});
