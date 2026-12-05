import type { ReactElement } from "react";
import { fireEvent, render as rtlRender, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import type { ChartPoint } from "../lib/balanceChart";
import { openTip } from "../test/tooltip";
import { TooltipProvider } from "./Tooltip";
import css from "../index.css?raw";
import { TrendChart } from "./TrendChart";

const render = (ui: ReactElement) => rtlRender(ui, { wrapper: TooltipProvider });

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
    // No stroke-drawing timing of its own: the one reveal uncovers it (#1152).
    expect(line).not.toHaveAttribute("pathLength");
    expect(line.getAttribute("class")).toBeNull();
    const stops = chart.querySelectorAll("linearGradient stop");
    expect([...stops].map((s) => s.getAttribute("stop-color"))).toEqual([
      "var(--color-primary)",
      "var(--color-primary)",
    ]);
    // Gridlines carry the window's exact high and low, compact.
    expect(chart).toHaveTextContent("$182k");
    expect(chart).toHaveTextContent("$150k");
    // The date axis ticks each month start.
    expect([...screen.getByTestId("chart-axis").querySelectorAll("text")].map((t) => t.textContent)).toEqual([
      "Sep",
      "Oct",
      "Nov",
    ]);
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
    // A mark's words are in the day card when its day is hovered or reached
    // by the arrow keys; a day without one shows no card (#1143).
    const chart = screen.getByRole("img", { name: "Balance" });
    const card = screen.getByTestId("chart-day-card");
    expect(card).toHaveClass("hidden");
    fireEvent.keyDown(chart, { key: "ArrowLeft" });
    expect(card).not.toHaveClass("hidden");
    expect(card).toHaveTextContent("Low $150,000.00 · Oct 1, 2026");
    expect(card).toHaveAttribute("aria-hidden", "true");
    fireEvent.keyDown(chart, { key: "ArrowRight" });
    expect(card).toHaveClass("hidden");
    // The pointer anywhere over that day does the same: x 360 of 720 is the middle point.
    fireEvent.pointerMove(chart, { pointerType: "mouse", clientX: 360 });
    expect(card).toHaveTextContent("Low $150,000.00 · Oct 1, 2026");
    fireEvent.pointerLeave(chart);
    expect(card).toHaveClass("hidden");
    // Not a DOM title, and no tooltip: the card is the one surface.
    expect(chart.querySelector("title")).toBeNull();
    expect(openTip()).toBeNull();
    // Not marked "direct": the words are not written on the chart.
    expect(screen.queryByTestId("chart-mark-label")).toBeNull();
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

  it("draws the projected part as dashed steps without fill, a band, one dot per event day (#1143)", () => {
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
        dots={[1, 2]}
        marks={[{ index: 2, label: "High" }]}
      />,
    );
    // Solid and smooth up to the dash point; from it, steps (H then V), dashed.
    expect(screen.getByTestId("chart-line").getAttribute("d")).toMatch(/^M[\d.]+,[\d.]+L/);
    const projected = screen.getByTestId("chart-projected");
    expect(projected).toHaveAttribute("stroke-dasharray", "5 5");
    expect(projected.getAttribute("d")).toMatch(/^M[\d.]+,[\d.]+H[\d.]+V[\d.]+$/);
    // The fill covers the solid part only: it closes at the dash point's x.
    const fill = screen.getByTestId("chart-area").getAttribute("d")!;
    const dashX = projected.getAttribute("d")!.match(/^M([\d.]+),/)![1];
    expect(fill).toContain(`L${dashX},`);
    // The band widens the scale: its own extremes label the gridlines.
    expect(screen.getByTestId("chart-band")).toHaveAttribute("fill", "var(--chart-band)");
    const chart = screen.getByRole("img", { name: "Forecast" });
    expect(chart).toHaveTextContent("$190k");
    expect(chart).toHaveTextContent("$140k");
    expect(screen.getAllByTestId("chart-dot")).toHaveLength(2);
    // The last point is not today here, so it can carry a mark, in its card.
    fireEvent.keyDown(chart, { key: "End" });
    expect(screen.getByTestId("chart-day-card")).toHaveTextContent("High $182,028.02 · Nov 1, 2026");
  });

  it("dashes everything from today when dashFrom is 0: no solid line, no fill", () => {
    render(<TrendChart points={POINTS} currency="USD" label="Forecast" drawKey="f" nowIndex={0} dashFrom={0} />);
    expect(screen.queryByTestId("chart-line")).toBeNull();
    expect(screen.queryByTestId("chart-area")).toBeNull();
    expect(screen.getByTestId("chart-projected").getAttribute("d")).toMatch(/^M[\d.]+,[\d.]+(H[\d.]+V[\d.]+){2}$/);
  });

  it("keeps the header one fixed row that cannot wrap, with the range beside it (#1143)", () => {
    const long = "Acme Corp Payroll +$2,400.00 · Car loan payment -$455.00 · ".repeat(6);
    render(
      <TrendChart
        points={POINTS}
        currency="USD"
        label="Forecast"
        drawKey="f"
        header={(hovered) => <span>{hovered ? long : "Low $150,000.00"}</span>}
        range={{ value: "30", options: [{ value: "30", label: "30d" }], onChange: () => {} }}
      />,
    );
    const row = screen.getByTestId("chart-header");
    const contract = ["h-7", "overflow-hidden", "whitespace-nowrap", "min-w-0", "flex-1"];
    expect(row).toHaveClass(...contract);
    expect(row).toHaveAttribute("aria-live", "polite");
    // The switch shares the row, outside the clipped part, and stays there
    // whatever the hovered day says.
    const rangeSwitch = screen.getByLabelText("Range");
    expect(row.parentElement).toContainElement(rangeSwitch);
    expect(row).not.toContainElement(rangeSwitch);
    fireEvent.keyDown(screen.getByRole("img"), { key: "Home" });
    expect(row).toHaveTextContent(long.trim());
    expect(row).toHaveClass(...contract);
    expect(row.parentElement).toContainElement(rangeSwitch);
    expect(row).not.toContainElement(rangeSwitch);
  });

  it("puts the range switch on its own row next to a title, never in the live row", () => {
    render(
      <TrendChart
        points={POINTS}
        currency="USD"
        label="Balance"
        drawKey="k"
        title={<p>Balance history</p>}
        header={(hovered) => <span>{hovered ? hovered.date : "summary"}</span>}
        range={{ value: "1y", options: [{ value: "1y", label: "1Y" }], onChange: () => {} }}
      />,
    );
    const row = screen.getByTestId("chart-header");
    expect(row.parentElement).not.toContainElement(screen.getByRole("button", { name: "1Y" }));
    expect(screen.getByText("Balance history").parentElement?.parentElement).toContainElement(
      screen.getByRole("button", { name: "1Y" }),
    );
  });

  it("shows a caller's day card for a day with content, under the crosshair, one element throughout", () => {
    render(
      <TrendChart
        points={POINTS}
        currency="USD"
        label="Forecast"
        drawKey="f"
        dayCard={(point, index) => (index === 1 ? <p>Rent on {point.date}</p> : null)}
      />,
    );
    const chart = screen.getByRole("img");
    const card = screen.getByTestId("chart-day-card");
    expect(card).toHaveClass("hidden", "absolute", "pointer-events-none");
    fireEvent.keyDown(chart, { key: "Home" });
    expect(card).toHaveClass("hidden");
    fireEvent.keyDown(chart, { key: "ArrowRight" });
    expect(screen.getByTestId("chart-day-card")).toBe(card);
    expect(card).not.toHaveClass("hidden");
    expect(card).toHaveTextContent("Rent on 2026-10-01");
    // Under the plot (220 high at 720 wide), centred on the crosshair
    // (Oct 1 is x 354 of 720) and as wide as a card: 300.
    expect(card.style.top).toBe("222px");
    expect(card.style.width).toBe("300px");
    expect(card.style.left).toBe("204px");
    // At the right edge it is clamped inside the chart.
    fireEvent.keyDown(chart, { key: "End" });
    expect(card.style.left).toBe("420px");
  });

  it("labels a direct mark beside it and shades projected days below a reference (#1143)", () => {
    const series: ChartPoint[] = [
      { date: "2026-12-01", balance: "3000.00" },
      { date: "2026-12-02", balance: "1500.00" },
      { date: "2026-12-03", balance: "1200.00" },
      { date: "2026-12-04", balance: "2600.00" },
    ];
    const { rerender } = render(
      <TrendChart
        points={series}
        currency="USD"
        label="Forecast"
        drawKey="f"
        nowIndex={0}
        dashFrom={0}
        marks={[{ index: 2, label: "Low", direct: true }]}
        references={[{ id: "floor", value: "2000.00", label: "Floor" }]}
      />,
    );
    const label = screen.getByTestId("chart-mark-label");
    expect(label).toHaveTextContent("Low $1,200.00 · Dec 3");
    expect(label).toHaveAttribute("fill", "var(--color-destructive)");
    // The point sits right of centre, so the words run to its left, below it.
    expect(label).toHaveAttribute("text-anchor", "end");
    // Two days below the floor: two shaded spans, from the floor down to the step.
    const shade = screen.getByTestId("chart-shortfall");
    expect(shade).toHaveAttribute("fill", "var(--color-destructive)");
    expect(shade.getAttribute("d")!.match(/M/g)).toHaveLength(2);
    // Above the floor: no shade, and the label in the foreground colour.
    rerender(
      <TrendChart
        points={series}
        currency="USD"
        label="Forecast"
        drawKey="f"
        nowIndex={0}
        dashFrom={0}
        marks={[{ index: 2, label: "Low", direct: true }]}
        references={[{ id: "floor", value: "1000.00", label: "Floor" }]}
      />,
    );
    expect(screen.queryByTestId("chart-shortfall")).toBeNull();
    expect(screen.getByTestId("chart-mark-label")).toHaveAttribute("fill", "var(--color-foreground)");
  });

  it("draws no event dots over a window longer than 120 days", () => {
    const long: ChartPoint[] = [
      { date: "2026-01-01", balance: "10.00" },
      { date: "2026-03-01", balance: "20.00" },
      { date: "2026-06-01", balance: "30.00" },
    ];
    render(<TrendChart points={long} currency="USD" label="Year" drawKey="y" dots={[1]} />);
    expect(screen.queryByTestId("chart-dot")).toBeNull();
  });

  it("labels the first date beside a lone month tick, unless they would touch", () => {
    const axis = () => [...screen.getByTestId("chart-axis").querySelectorAll("text")].map((t) => t.textContent);
    // A 30-day forecast, Dec 5 to Jan 4: one month start, near the right.
    const month: ChartPoint[] = [
      { date: "2026-12-05", balance: "10.00" },
      { date: "2027-01-04", balance: "20.00" },
    ];
    const { unmount } = render(<TrendChart points={month} currency="USD" label="Month" drawKey="m" />);
    expect(axis()).toEqual(["Dec 5", "Jan 2027"]);
    expect(screen.getByTestId("chart-axis-start")).toHaveAttribute("x", "12");
    unmount();
    // Dec 30 to Jan 28: the tick sits two days in, where "Dec 30" would run into it.
    const early: ChartPoint[] = [
      { date: "2026-12-30", balance: "10.00" },
      { date: "2027-01-28", balance: "20.00" },
    ];
    render(<TrendChart points={early} currency="USD" label="Month" drawKey="m" />);
    expect(axis()).toEqual(["Jan 2027"]);
    expect(screen.queryByTestId("chart-axis-start")).toBeNull();
  });

  it("falls back to the first and last date when the window holds no month start", () => {
    const week: ChartPoint[] = [
      { date: "2026-12-05", balance: "10.00" },
      { date: "2026-12-12", balance: "20.00" },
    ];
    render(<TrendChart points={week} currency="USD" label="Week" drawKey="w" />);
    expect([...screen.getByTestId("chart-axis").querySelectorAll("text")].map((t) => t.textContent)).toEqual([
      "Dec 5",
      "Dec 12",
    ]);
  });

  it("draws no dashed part or band unless asked", () => {
    render(<TrendChart points={POINTS} currency="USD" label="Plain" drawKey="p" band={[{ low: "1", high: "2" }]} />);
    expect(screen.queryByTestId("chart-projected")).toBeNull();
    // A band that does not cover every point is left out.
    expect(screen.queryByTestId("chart-band")).toBeNull();
    expect(screen.getByTestId("chart-line").getAttribute("d")).toMatch(/C/);
  });
});

describe("TrendChart for history and forecast in one (#1144)", () => {
  const JOINED: ChartPoint[] = [
    { date: "2026-10-01", balance: "100.00" },
    { date: "2026-11-01", balance: "120.00" },
    { date: "2026-11-01", balance: "90.00" },
    { date: "2026-11-15", balance: "60.00" },
  ];

  it("draws a Today divider through today's point", () => {
    render(<TrendChart points={JOINED} currency="USD" label="Joined" drawKey="j" nowIndex={1} dashFrom={1} todayLine />);
    const today = screen.getByTestId("chart-today");
    expect(today).toHaveTextContent("Today");
    const x = Number(today.querySelector("line")!.getAttribute("x1"));
    const start = Number(screen.getByTestId("chart-projected").getAttribute("d")!.match(/^M([\d.]+),/)![1]);
    expect(Math.abs(start - x)).toBeLessThan(0.1);
  });

  it("shades a band that starts at the forecast, in steps, and leaves a reference unshaded when asked", () => {
    render(
      <TrendChart
        points={JOINED}
        currency="USD"
        label="Joined"
        drawKey="j"
        nowIndex={1}
        dashFrom={1}
        band={[null, { low: "120.00", high: "120.00" }, { low: "80.00", high: "95.00" }, { low: "40.00", high: "70.00" }]}
        references={[{ id: "floor", value: "70.00", label: "Minimum", shade: false }]}
      />,
    );
    expect(screen.getByTestId("chart-band").getAttribute("d")).toMatch(/^M[\d.]+,[\d.]+H/);
    expect(screen.queryByTestId("chart-shortfall")).toBeNull();
  });

  it("leaves out a band with a gap after its start", () => {
    render(
      <TrendChart
        points={JOINED}
        currency="USD"
        label="Joined"
        drawKey="j"
        band={[null, { low: "1", high: "2" }, null, { low: "1", high: "2" }]}
      />,
    );
    expect(screen.queryByTestId("chart-band")).toBeNull();
  });
});

describe("TrendChart draw-in: one reveal (#1152)", () => {
  // History on Sep 1 and Oct 1, today Oct 1, then two days ahead, the first
  // below a floor: every part of the series is present.
  const JOINED: ChartPoint[] = [
    { date: "2026-09-01", balance: "900.00" },
    { date: "2026-10-01", balance: "800.00" },
    { date: "2026-10-15", balance: "50.00" },
    { date: "2026-10-31", balance: "300.00" },
  ];
  const chart = (props: { stale?: boolean } = {}) => (
    <TrendChart
      points={JOINED}
      currency="USD"
      label="Balance"
      drawKey="k"
      dashFrom={1}
      nowIndex={1}
      todayLine
      band={[null, { low: "800.00", high: "800.00" }, { low: "0.00", high: "90.00" }, { low: "200.00", high: "400.00" }]}
      references={[{ id: "floor", value: "100.00", label: "Minimum" }]}
      marks={[{ index: 2, label: "Low", direct: true }]}
      dots={[2, 3]}
      header={(hovered) => (hovered ? `Hovered ${hovered.date}` : "At rest")}
      {...props}
    />
  );

  it("puts every part of the series behind the one clip that widens across the plot", () => {
    const { container } = render(chart());
    const rects = container.querySelectorAll("rect.chart-reveal");
    expect(rects).toHaveLength(1);
    const clipId = rects[0].closest("clipPath")!.id;
    expect(clipId).not.toBe("");
    for (const id of ["chart-line", "chart-area", "chart-projected", "chart-band", "chart-shortfall", "chart-today", "chart-mark-label"]) {
      const clipped = screen.getByTestId(id).closest("[clip-path]");
      expect(clipped, id).not.toBeNull();
      expect(clipped!.getAttribute("clip-path"), id).toBe(`url(#${clipId})`);
    }
    // No second clock: nothing strokes itself in or fades on its own.
    expect(container.querySelector(".chart-draw, .chart-rise, [pathLength]")).toBeNull();
    // Gridlines, the floor and the axis are not behind it; the dots and
    // rings pop instead.
    for (const id of ["chart-floor", "chart-axis"]) expect(screen.getByTestId(id).closest("[clip-path]"), id).toBeNull();
    for (const dot of screen.getAllByTestId("chart-dot")) {
      expect(dot).toHaveClass("chart-pop");
      expect(dot.closest("[clip-path]")).toBeNull();
    }
  });

  it("keeps the entrance's stylesheet to one reveal, the pops after it", () => {
    expect(css).not.toMatch(/chart-draw|chart-rise/);
    const seconds = (rule: string) => (css.match(new RegExp(`\\.${rule} \\{[^}]*animation: ([^;]+);`))?.[1] ?? "").match(/[\d.]+s/g)!.map(parseFloat);
    const [reveal] = seconds("chart-reveal");
    const [pop, popDelay] = seconds("chart-pop");
    const [, pulseDelay] = seconds("chart-pulse");
    expect(reveal).toBe(1.1);
    expect(popDelay).toBeGreaterThanOrEqual(reveal);
    expect(pulseDelay).toBeGreaterThanOrEqual(popDelay + pop);
    // Reduced motion switches all three off.
    expect(css).toMatch(/prefers-reduced-motion: reduce\)\s*\{\s*\.chart-reveal,\s*\.chart-pop,\s*\.chart-pulse\s*\{\s*animation: none;/);
  });

  it("dims a stale chart in place and answers no hover until fresh data comes", () => {
    const { rerender } = render(chart({ stale: true }));
    const svg = screen.getByRole("img", { name: "Balance" });
    expect(svg).toHaveClass("opacity-50");
    expect(screen.getByTestId("chart-header")).toHaveClass("opacity-50");
    expect(svg.parentElement).toHaveAttribute("aria-busy", "true");
    fireEvent.pointerMove(svg, { clientX: 100, clientY: 50 });
    fireEvent.keyDown(svg, { key: "Home" });
    expect(screen.queryByTestId("chart-crosshair")).toBeNull();
    expect(screen.getByTestId("chart-header")).toHaveTextContent("At rest");

    rerender(chart());
    const fresh = screen.getByRole("img", { name: "Balance" });
    // The same svg (same key): it is not drawn again.
    expect(fresh).toBe(svg);
    expect(fresh).not.toHaveClass("opacity-50");
    expect(fresh.parentElement).not.toHaveAttribute("aria-busy");
    fireEvent.keyDown(fresh, { key: "Home" });
    expect(screen.getByTestId("chart-crosshair")).toBeInTheDocument();
  });
});
