import { fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import type { ChartPoint } from "../lib/balanceChart";
import { TrendChart } from "./TrendChart";

const POINTS: ChartPoint[] = [
  { date: "2026-09-01", balance: "160600.00" },
  { date: "2026-10-01", balance: "150000.00" },
  { date: "2026-11-01", balance: "182028.02" },
];

describe("TrendChart (#818)", () => {
  it("draws one line over a soft fill in the primary token, named for a screen reader", () => {
    render(<TrendChart points={POINTS} currency="USD" label="Net worth over three months" drawKey="3m" />);
    const chart = screen.getByRole("img", { name: "Net worth over three months" });
    const line = screen.getByTestId("chart-line");
    expect(line).toHaveAttribute("stroke", "var(--color-primary)");
    expect(line).toHaveClass("chart-draw");
    const stops = chart.querySelectorAll("linearGradient stop");
    expect([...stops].map((s) => s.getAttribute("stop-color"))).toEqual([
      "var(--color-primary)",
      "var(--color-primary)",
    ]);
    // Gridlines carry the window's exact high and low, compact.
    expect(chart).toHaveTextContent("$182k");
    expect(chart).toHaveTextContent("$150k");
    expect(chart).toHaveTextContent("Sep 1");
  });

  it("marks points, draws references, and offers a range switch", async () => {
    const onRange = vi.fn();
    render(
      <TrendChart
        points={POINTS}
        currency="USD"
        label="Balance"
        drawKey="k"
        marks={[{ index: 1, label: "Low" }]}
        references={[{ id: "floor", value: "155000", label: "Floor" }]}
        range={{
          value: "3m",
          options: [
            { value: "3m", label: "3M" },
            { value: "1y", label: "1Y" },
          ],
          onChange: onRange,
        }}
      />,
    );
    expect([...document.querySelectorAll("circle title")].map((t) => t.textContent)).toEqual(["Low $150,000.00 · Oct 1, 2026"]);
    expect(screen.getByTestId("chart-floor")).toHaveTextContent("Floor $155k");
    expect(screen.getByRole("button", { name: "3M" })).toHaveAttribute("aria-pressed", "true");
    await userEvent.click(screen.getByRole("button", { name: "1Y" }));
    expect(onRange).toHaveBeenCalledWith("1y");
  });

  it("reads each day from the keyboard into the header and picks it on Enter", () => {
    const onPick = vi.fn();
    render(
      <TrendChart
        points={POINTS}
        currency="USD"
        label="Balance"
        drawKey="k"
        onPick={onPick}
        header={(hovered) => <p data-testid="header">{hovered ? hovered.date : "summary"}</p>}
      />,
    );
    const chart = screen.getByRole("img");
    expect(screen.getByTestId("header")).toHaveTextContent("summary");
    fireEvent.keyDown(chart, { key: "ArrowLeft" });
    expect(screen.getByTestId("header")).toHaveTextContent("2026-10-01");
    expect(screen.getByTestId("chart-crosshair")).toBeInTheDocument();
    fireEvent.keyDown(chart, { key: "Home" });
    fireEvent.keyDown(chart, { key: "Enter" });
    expect(onPick).toHaveBeenCalledWith("2026-09-01");
    fireEvent.keyDown(chart, { key: "Escape" });
    expect(screen.queryByTestId("chart-crosshair")).not.toBeInTheDocument();
    expect(screen.getByTestId("header")).toHaveTextContent("summary");
  });

  it("shows a skeleton while loading, a message when empty, and an error", () => {
    const { container, rerender } = render(
      <TrendChart points={null} currency="USD" label="" drawKey="k" loading empty="Nothing yet." />,
    );
    expect(container.querySelector(".animate-pulse")).not.toBeNull();
    expect(screen.queryByText("Nothing yet.")).not.toBeInTheDocument();

    rerender(<TrendChart points={null} currency="USD" label="" drawKey="k" empty="Nothing yet." />);
    expect(screen.getByText("Nothing yet.")).toBeInTheDocument();
    expect(screen.queryByRole("img")).not.toBeInTheDocument();

    rerender(<TrendChart points={[POINTS[0]]} currency="USD" label="" drawKey="k" error="Could not load." />);
    expect(screen.getByRole("alert")).toHaveTextContent("Could not load.");
    expect(screen.queryByRole("img")).not.toBeInTheDocument();
  });

  it("dashes the projected part, shades a band, dots events and puts today first (#829)", () => {
    render(
      <TrendChart
        points={POINTS}
        currency="USD"
        label="Forecast"
        drawKey="f"
        nowIndex={0}
        dashFrom={1}
        band={[
          { low: "160600.00", high: "160600.00" },
          { low: "140000.00", high: "151000.00" },
          { low: "170000.00", high: "190000.00" },
        ]}
        dots={[{ index: 2, title: "Paycheck", hollow: true }]}
        marks={[{ index: 2, label: "High" }]}
      />,
    );
    // The line is solid up to the dash point and a dashed copy follows it.
    expect(screen.getByTestId("chart-line")).toHaveAttribute("clip-path");
    expect(screen.getByTestId("chart-projected")).toHaveAttribute("stroke-dasharray", "5 5");
    // The band widens the scale: its own extremes label the gridlines.
    expect(screen.getByTestId("chart-band")).toHaveAttribute("fill", "var(--chart-band)");
    const chart = screen.getByRole("img", { name: "Forecast" });
    expect(chart).toHaveTextContent("$190k");
    expect(chart).toHaveTextContent("$140k");
    // The last point is not today here, so it can carry a mark.
    const titles = [...document.querySelectorAll("circle title")].map((t) => t.textContent);
    expect(titles).toEqual(["Paycheck", "High $182,028.02 · Nov 1, 2026"]);
  });

  it("draws no dashed part or band unless asked", () => {
    render(<TrendChart points={POINTS} currency="USD" label="Plain" drawKey="p" band={[{ low: "1", high: "2" }]} />);
    expect(screen.queryByTestId("chart-projected")).toBeNull();
    // A band that does not cover every point is left out.
    expect(screen.queryByTestId("chart-band")).toBeNull();
    expect(screen.getByTestId("chart-line")).not.toHaveAttribute("clip-path");
  });
});
