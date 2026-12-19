import type { ReactElement } from "react";
import { fireEvent, render as rtlRender, screen, within } from "@testing-library/react";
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
        scheduled={[1, 2]}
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
    // One ring per scheduled day, none under the High mark's own ring.
    expect(screen.getAllByTestId("chart-dot")).toHaveLength(1);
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

  it("draws no event rings on the line where a day gets under 2 px, but keeps the row (#1442)", () => {
    // 516 days over 696 px: 1.35 px a day.
    const long: ChartPoint[] = [
      { date: "2025-01-01", balance: "10.00" },
      { date: "2025-09-01", balance: "20.00" },
      { date: "2026-06-01", balance: "30.00" },
    ];
    render(<TrendChart points={long} currency="USD" label="Year" drawKey="y" scheduled={[1]} />);
    expect(screen.queryByTestId("chart-dot")).toBeNull();
    expect(screen.getAllByTestId("chart-scheduled-target")).toHaveLength(1);
  });

  it("rings the scheduled days on the default 3 months back and 30 days ahead (#1442)", () => {
    // 121 days over 696 px: 5.75 px a day.
    const window: ChartPoint[] = [
      { date: "2026-08-03", balance: "10.00" },
      { date: "2026-11-02", balance: "20.00" },
      { date: "2026-11-20", balance: "15.00" },
      { date: "2026-12-02", balance: "30.00" },
    ];
    render(<TrendChart points={window} currency="USD" label="Default" drawKey="d" nowIndex={1} dashFrom={1} scheduled={[2, 3]} />);
    expect(screen.getAllByTestId("chart-dot")).toHaveLength(2);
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
      scheduled={[2, 3]}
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

describe("TrendChart, value format and gap (#1344)", () => {
  it("labels the axis with a caller's format", () => {
    const growth: ChartPoint[] = [
      { date: "2026-09-01", balance: "0" },
      { date: "2026-10-01", balance: "-0.02" },
      { date: "2026-11-01", balance: "0.081" },
    ];
    render(<TrendChart points={growth} currency="USD" label="Growth" drawKey="g" formatValue={(v) => `${v} as pct`} />);
    const chart = screen.getByRole("img", { name: "Growth" });
    expect(chart).toHaveTextContent("0.081 as pct");
    expect(chart).toHaveTextContent("-0.02 as pct");
    expect(chart).not.toHaveTextContent("$");
  });

  it("brackets and labels the gap to another line at the right edge", () => {
    const putIn: ChartPoint[] = POINTS.map((p) => ({ date: p.date, balance: "150000.00" }));
    render(
      <TrendChart points={POINTS} currency="USD" label="Value" drawKey="v"
        additionalLines={[{ id: "put-in", points: putIn, color: "gray", dash: "5 4" }]}
        gap={{ to: "put-in", label: "+$32,028 gain", tone: "positive" }} />,
    );
    const gap = screen.getByTestId("chart-gap");
    expect(gap).toHaveTextContent("+$32,028 gain");
    expect(gap.querySelector("text")).toHaveAttribute("fill", "var(--color-success)");
  });

  it("draws no gap when the other line is missing", () => {
    render(<TrendChart points={POINTS} currency="USD" label="Value" drawKey="v" gap={{ to: "put-in", label: "x" }} />);
    expect(screen.queryByTestId("chart-gap")).not.toBeInTheDocument();
  });

  it("sets the gap's label clear of another line that ends inside it", () => {
    const flat = (balance: string): ChartPoint[] => POINTS.map((p) => ({ date: p.date, balance }));
    // The value ends at 182028.02, the dashed line at 150000; a benchmark ends
    // half way, where the label would otherwise sit.
    render(
      <TrendChart points={POINTS} currency="USD" label="Value" drawKey="v"
        additionalLines={[
          { id: "put-in", points: flat("150000.00"), color: "gray", dash: "5 4" },
          { id: "benchmark-0", points: flat("166014.01"), color: "blue" },
        ]}
        gap={{ to: "put-in", label: "+$32,028 gain" }} />,
    );
    const end = (d: string) => Number(d.trim().split(/[ ,LMC]+/).filter(Boolean).at(-1));
    const benchmarkY = end(screen.getByTestId("chart-line-benchmark-0").getAttribute("d")!);
    const labelY = Number(screen.getByTestId("chart-gap").querySelector("text")!.getAttribute("y")) - 4;
    expect(Math.abs(labelY - benchmarkY)).toBeGreaterThan(8);
    expect(screen.getByTestId("chart-gap").querySelector("text")).toHaveAttribute("fill", "var(--color-foreground)");
  });
});


describe("TrendChart scheduled days (#1442)", () => {
  // 31 days, one a day: at the default 720 px width (pad 12 each side) the
  // days are 23.2 px apart, day i at x = 12 + 23.2 i. Days 10 and 20 are
  // scheduled.
  const DAYS: ChartPoint[] = Array.from({ length: 31 }, (_, i) => ({
    date: `2026-12-${String(i + 1).padStart(2, "0")}`,
    balance: `${1000 + i}.00`,
  }));
  const x = (i: number) => 12 + (696 / 30) * i;
  const card = (point: ChartPoint) => (point.date === "2026-12-11" || point.date === "2026-12-21" ? `Card ${point.date}` : null);
  const words = (point: ChartPoint) => (card(point) ? `Words ${point.date}` : null);
  const chart = (onPick = vi.fn()) => {
    render(
      <TrendChart
        points={DAYS}
        currency="USD"
        label="Forecast"
        drawKey="d"
        nowIndex={0}
        dashFrom={0}
        scheduled={[10, 20]}
        header={(p) => (p ? p.date : "At rest")}
        dayCard={card}
        dayWords={words}
        onPick={onPick}
      />,
    );
    return screen.getByRole("img", { name: "Forecast" });
  };
  const header = () => screen.getByTestId("chart-header");

  it("snaps to a scheduled day within 12 px and reads the nearest day past that", () => {
    const svg = chart();
    // 12 px right of day 10 the nearest day is 11 (11.2 px away): it snaps to 10.
    fireEvent.pointerMove(svg, { pointerType: "mouse", clientX: x(10) + 12 });
    expect(header()).toHaveTextContent("2026-12-11");
    fireEvent.pointerMove(svg, { pointerType: "mouse", clientX: x(10) + 13 });
    expect(header()).toHaveTextContent("2026-12-12");
    // From the left too, and on the row under the axis alike.
    fireEvent.pointerMove(svg, { pointerType: "mouse", clientX: x(20) - 12, clientY: 220 });
    expect(header()).toHaveTextContent("2026-12-21");
    fireEvent.pointerMove(svg, { pointerType: "mouse", clientX: x(3) });
    expect(header()).toHaveTextContent("2026-12-04");
  });

  it("draws 8 px rings, a row of targets at least 24 px wide, and a guide line through the row", () => {
    const svg = chart();
    const rings = screen.getAllByTestId("chart-dot");
    expect(rings).toHaveLength(2);
    for (const ring of rings) expect(ring).toHaveAttribute("r", "4");
    const targets = screen.getAllByTestId("chart-scheduled-target");
    expect(targets.map((t) => t.getAttribute("data-date"))).toEqual(["2026-12-11", "2026-12-21"]);
    for (const t of targets) expect(Number(t.querySelector("rect")!.getAttribute("width"))).toBeGreaterThanOrEqual(24);
    // The row sits under the date axis' labels.
    const axisY = Number(screen.getByTestId("chart-axis").querySelector("text")!.getAttribute("y"));
    const rowY = Number(targets[0].querySelector("rect")!.getAttribute("y"));
    expect(rowY).toBeGreaterThan(axisY);

    fireEvent.pointerMove(svg, { pointerType: "mouse", clientX: x(10) });
    const guide = screen.getByTestId("chart-guide");
    expect(Number(guide.getAttribute("y2"))).toBeGreaterThan(rowY);
    // The active point grows past a ring, and its row mark fills.
    expect(screen.getByTestId("chart-active-point")).toHaveAttribute("r", "6");
    expect(targets[0]).toHaveAttribute("data-active", "true");
  });

  it("pins the card on a click until Esc or a click elsewhere", () => {
    const onPick = vi.fn();
    const svg = chart(onPick);
    const dayCard = screen.getByTestId("chart-day-card");
    fireEvent.pointerMove(svg, { pointerType: "mouse", clientX: x(10) + 5 });
    fireEvent.click(svg, { clientX: x(10) + 5 });
    expect(onPick).toHaveBeenLastCalledWith("2026-12-11");
    expect(dayCard).toHaveAttribute("data-pinned", "true");
    expect(dayCard).toHaveTextContent("Card 2026-12-11");
    // The pointer moving on, or leaving, does not move or close it.
    fireEvent.pointerMove(svg, { pointerType: "mouse", clientX: x(25) });
    fireEvent.pointerLeave(svg, { pointerType: "mouse" });
    fireEvent.blur(svg);
    expect(dayCard).toHaveTextContent("Card 2026-12-11");
    expect(header()).toHaveTextContent("2026-12-11");
    // A click on another day moves the pin there (snapped).
    fireEvent.pointerDown(svg, { pointerType: "mouse", clientX: x(20) + 9 });
    fireEvent.click(svg, { clientX: x(20) + 9 });
    expect(dayCard).toHaveTextContent("Card 2026-12-21");
    expect(onPick).toHaveBeenLastCalledWith("2026-12-21");
    // Esc closes it.
    fireEvent.keyDown(svg, { key: "Escape" });
    expect(dayCard).not.toHaveAttribute("data-pinned");
    expect(dayCard).toHaveClass("hidden");
    expect(header()).toHaveTextContent("At rest");

    // Pinned again, a click elsewhere on the page closes it.
    fireEvent.click(svg, { clientX: x(10) });
    expect(dayCard).toHaveAttribute("data-pinned", "true");
    fireEvent.pointerDown(document.body);
    expect(dayCard).not.toHaveAttribute("data-pinned");
    expect(dayCard).toHaveClass("hidden");
  });

  it("pins only a day with a card: another day opens in the register and frees the pointer", () => {
    const onPick = vi.fn();
    const svg = chart(onPick);
    const dayCard = screen.getByTestId("chart-day-card");
    // Day 3 has no card: the click picks it, nothing pins, hover goes on.
    fireEvent.pointerDown(svg, { pointerType: "mouse", clientX: x(3) });
    fireEvent.click(svg, { clientX: x(3) });
    expect(onPick).toHaveBeenLastCalledWith("2026-12-04");
    expect(dayCard).not.toHaveAttribute("data-pinned");
    fireEvent.pointerMove(svg, { pointerType: "mouse", clientX: x(5) });
    expect(header()).toHaveTextContent("2026-12-06");
    // Pinned on day 10, a click on a day without a card lets go again.
    fireEvent.click(svg, { clientX: x(10) });
    expect(dayCard).toHaveAttribute("data-pinned", "true");
    fireEvent.click(svg, { clientX: x(15) });
    expect(onPick).toHaveBeenLastCalledWith("2026-12-16");
    expect(dayCard).not.toHaveAttribute("data-pinned");
    fireEvent.pointerMove(svg, { pointerType: "mouse", clientX: x(25) });
    expect(header()).toHaveTextContent("2026-12-26");
    // Enter on a day without a card picks it without pinning.
    fireEvent.keyDown(svg, { key: "Enter" });
    expect(onPick).toHaveBeenLastCalledWith("2026-12-26");
    expect(dayCard).not.toHaveAttribute("data-pinned");
  });

  it("never pins on a tap, so a finger can scrub along the line", () => {
    const onPick = vi.fn();
    const svg = chart(onPick);
    const dayCard = screen.getByTestId("chart-day-card");
    fireEvent.pointerDown(svg, { pointerType: "touch", clientX: x(10) });
    fireEvent.click(svg, { clientX: x(10) });
    expect(onPick).toHaveBeenLastCalledWith("2026-12-11");
    expect(dayCard).not.toHaveAttribute("data-pinned");
    // The card stays after the finger lifts (the touch leaves the svg) ...
    fireEvent.pointerLeave(svg, { pointerType: "touch" });
    expect(dayCard).toHaveTextContent("Card 2026-12-11");
    // ... and dragging moves on.
    fireEvent.pointerMove(svg, { pointerType: "touch", clientX: x(20) });
    expect(header()).toHaveTextContent("2026-12-21");
    // A card the mouse pinned moves and lets go under a finger.
    fireEvent.pointerDown(svg, { pointerType: "mouse", clientX: x(10) });
    fireEvent.click(svg, { clientX: x(10) });
    expect(dayCard).toHaveAttribute("data-pinned", "true");
    fireEvent.pointerDown(svg, { pointerType: "touch", clientX: x(4) });
    expect(dayCard).not.toHaveAttribute("data-pinned");
    expect(header()).toHaveTextContent("2026-12-05");
    fireEvent.pointerMove(svg, { pointerType: "touch", clientX: x(6) });
    expect(header()).toHaveTextContent("2026-12-07");
  });

  it("jumps between scheduled days with [ and ], and Enter pins", () => {
    const onPick = vi.fn();
    const svg = chart(onPick);
    fireEvent.keyDown(svg, { key: "]" });
    expect(header()).toHaveTextContent("2026-12-11");
    fireEvent.keyDown(svg, { key: "]" });
    expect(header()).toHaveTextContent("2026-12-21");
    fireEvent.keyDown(svg, { key: "]" }); // the last stays
    expect(header()).toHaveTextContent("2026-12-21");
    fireEvent.keyDown(svg, { key: "[" });
    expect(header()).toHaveTextContent("2026-12-11");
    // From a day between, the nearest on each side.
    fireEvent.keyDown(svg, { key: "ArrowRight" });
    fireEvent.keyDown(svg, { key: "[" });
    expect(header()).toHaveTextContent("2026-12-11");
    // Before the first there is none earlier: the first.
    fireEvent.keyDown(svg, { key: "Home" });
    fireEvent.keyDown(svg, { key: "[" });
    expect(header()).toHaveTextContent("2026-12-11");
    fireEvent.keyDown(svg, { key: "Enter" });
    expect(onPick).toHaveBeenLastCalledWith("2026-12-11");
    expect(screen.getByTestId("chart-day-card")).toHaveAttribute("data-pinned", "true");
  });

  it("speaks the day card's words in the live row", () => {
    const svg = chart();
    fireEvent.keyDown(svg, { key: "]" });
    expect(header()).toHaveAttribute("aria-live", "polite");
    expect(within(header()).getByText("Words 2026-12-11")).toHaveClass("sr-only");
    fireEvent.keyDown(svg, { key: "ArrowRight" });
    expect(within(header()).queryByText(/Words/)).toBeNull();
  });

  it("leaves a chart that marks no scheduled days as it was: no row, no snap, no pin", () => {
    const onPick = vi.fn();
    render(<TrendChart points={DAYS} currency="USD" label="History" drawKey="h" dayCard={card} onPick={onPick} header={(p) => p?.date ?? ""} />);
    const svg = screen.getByRole("img", { name: "History" });
    expect(svg).toHaveAttribute("height", "220");
    expect(screen.queryByTestId("chart-scheduled-row")).toBeNull();
    fireEvent.pointerMove(svg, { pointerType: "mouse", clientX: x(10) + 12 });
    expect(screen.getByTestId("chart-header")).toHaveTextContent("2026-12-12");
    fireEvent.click(svg, { clientX: x(10) + 12 });
    expect(onPick).toHaveBeenLastCalledWith("2026-12-12");
    expect(screen.getByTestId("chart-day-card")).not.toHaveAttribute("data-pinned");
    fireEvent.pointerLeave(svg, { pointerType: "mouse" });
    expect(screen.getByTestId("chart-header")).toHaveTextContent("");
  });
});
