import { useState, type ReactElement } from "react";
import { fireEvent, render as rtlRender, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import type { ChartPoint } from "../lib/balanceChart";
import { openTip } from "../test/tooltip";
import { TooltipProvider } from "./Tooltip";
import css from "../index.css?raw";
import { TrendChart, type ChartDays } from "./TrendChart";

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

  it("draws the projected part as dashed steps without fill, one mark per scheduled day under the axis (#1143)", () => {
    render(
      <TrendChart
        points={POINTS}
        currency="USD"
        label="Forecast"
        drawKey="f"
        nowIndex={0}
        dashFrom={1}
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
    const chart = screen.getByRole("img", { name: "Forecast" });
    // Each scheduled day is marked in the row, never on the line (#1569).
    expect(screen.getAllByTestId("chart-scheduled-target")).toHaveLength(2);
    expect(screen.queryByTestId("chart-dot")).toBeNull();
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

  it("draws no dashed part unless asked", () => {
    render(<TrendChart points={POINTS} currency="USD" label="Plain" drawKey="p" />);
    expect(screen.queryByTestId("chart-projected")).toBeNull();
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

  it("leaves a reference unshaded when asked", () => {
    render(
      <TrendChart
        points={JOINED}
        currency="USD"
        label="Joined"
        drawKey="j"
        nowIndex={1}
        dashFrom={1}
        references={[{ id: "floor", value: "70.00", label: "Minimum", shade: false }]}
      />,
    );
    expect(screen.queryByTestId("chart-shortfall")).toBeNull();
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
    for (const id of ["chart-line", "chart-area", "chart-projected", "chart-shortfall", "chart-today", "chart-mark-label"]) {
      const clipped = screen.getByTestId(id).closest("[clip-path]");
      expect(clipped, id).not.toBeNull();
      expect(clipped!.getAttribute("clip-path"), id).toBe(`url(#${clipId})`);
    }
    // No second clock: nothing strokes itself in or fades on its own.
    expect(container.querySelector(".chart-draw, .chart-rise, [pathLength]")).toBeNull();
    // Gridlines, the floor and the axis are not behind it; the scheduled
    // days' marks pop instead.
    for (const id of ["chart-floor", "chart-axis"]) expect(screen.getByTestId(id).closest("[clip-path]"), id).toBeNull();
    for (const target of screen.getAllByTestId("chart-scheduled-target")) {
      expect(target.querySelector("[data-testid=chart-scheduled-tick]")).toHaveClass("chart-pop");
      expect(target.closest("[clip-path]")).toBeNull();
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

  it("draws no ring on the line, and a thin tick per scheduled day directly under the plot (#1569, #1902)", () => {
    const svg = chart();
    expect(screen.queryByTestId("chart-dot")).toBeNull();
    // On the plot only today's dot (and its pulse) is drawn.
    expect(svg.querySelectorAll("circle")).toHaveLength(2);
    const targets = screen.getAllByTestId("chart-scheduled-target");
    expect(targets.map((t) => t.getAttribute("data-date"))).toEqual(["2026-12-11", "2026-12-21"]);
    for (const t of targets) expect(Number(t.querySelector("rect")!.getAttribute("width"))).toBeGreaterThanOrEqual(24);
    // Each tick is centred on its day, between the plot's bottom edge and the dates.
    const ticks = screen.getAllByTestId("chart-scheduled-tick");
    const box = (el: Element, name: string) => Number(el.getAttribute(name));
    const baseline = 220 - 26;
    const axisY = box(screen.getByTestId("chart-axis").querySelector("text")!, "y");
    ticks.forEach((tick, i) => {
      expect(box(tick, "x") + box(tick, "width") / 2).toBeCloseTo(x([10, 20][i]), 5);
      expect(box(tick, "width")).toBeLessThanOrEqual(4);
      expect(box(tick, "y")).toBeGreaterThanOrEqual(baseline);
      expect(box(tick, "y")).toBeLessThanOrEqual(baseline + 4);
      // The dates' 10 px letters start below the tick.
      expect(box(tick, "y") + box(tick, "height")).toBeLessThan(axisY - 10);
    });

    fireEvent.pointerMove(svg, { pointerType: "mouse", clientX: x(10) });
    const guide = screen.getByTestId("chart-guide");
    expect(box(guide, "y2")).toBeGreaterThan(baseline);
    // The active point shows on the line, and its tick stands out.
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

describe("TrendChart choosing days (#1902)", () => {
  // The scheduled-days chart above: day i at x = 12 + 23.2 i, 10 and 20 scheduled.
  const DAYS: ChartPoint[] = Array.from({ length: 31 }, (_, i) => ({
    date: `2026-12-${String(i + 1).padStart(2, "0")}`,
    balance: `${1000 + i}.00`,
  }));
  const STEP = 696 / 30;
  const x = (i: number) => 12 + STEP * i;
  const card = (point: ChartPoint) => (point.date === "2026-12-11" ? "Card" : null);

  /** The chart beside a filter that holds what it chooses, as the register does. */
  function Held({ initial, onChoose }: { initial: ChartDays | null; onChoose: (days: ChartDays | null) => void }) {
    const [chosen, setChosen] = useState(initial);
    return (
      <>
        <button type="button" onClick={() => setChosen(null)}>Clear dates</button>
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
          chosen={chosen}
          onChoose={(days) => {
            onChoose(days);
            setChosen(days);
          }}
        />
      </>
    );
  }
  const chart = (initial: ChartDays | null = null) => {
    const onChoose = vi.fn();
    render(<Held initial={initial} onChoose={onChoose} />);
    return { svg: screen.getByRole("img", { name: "Forecast" }), onChoose };
  };
  const header = () => screen.getByTestId("chart-header");
  const band = () => {
    const el = screen.queryByTestId("chart-chosen");
    if (!el) return null;
    const rect = el.querySelector("rect")!;
    const left = Number(rect.getAttribute("x"));
    return [left, left + Number(rect.getAttribute("width"))];
  };
  const near = (got: number[] | null, want: number[]) => {
    expect(got).not.toBeNull();
    got!.forEach((v, i) => expect(v).toBeCloseTo(want[i], 5));
  };
  const mouse = (clientX: number) => ({ pointerType: "mouse", button: 0, clientX });
  const click = (svg: Element, clientX: number) => {
    fireEvent.pointerDown(svg, mouse(clientX));
    fireEvent.pointerUp(svg, mouse(clientX));
    fireEvent.click(svg, { clientX });
  };

  it("chooses the day clicked, drawn as a band, and clears it on a second click", () => {
    const { svg, onChoose } = chart();
    expect(band()).toBeNull();
    click(svg, x(10) + 5);
    expect(onChoose).toHaveBeenLastCalledWith({ start: "2026-12-11", end: "2026-12-11" });
    near(band(), [x(9.5), x(10.5)]);
    expect(screen.getByTestId("chart-day-card")).toHaveAttribute("data-pinned", "true");

    click(svg, x(10));
    expect(onChoose).toHaveBeenLastCalledWith(null);
    expect(band()).toBeNull();
    // The kept card lets go and the pointer reads again.
    expect(screen.getByTestId("chart-day-card")).not.toHaveAttribute("data-pinned");
    fireEvent.pointerMove(svg, mouse(x(4)));
    expect(header()).toHaveTextContent("2026-12-05");
  });

  it("chooses a range by dragging, either way, applied once on release", () => {
    const { svg, onChoose } = chart();
    fireEvent.pointerDown(svg, mouse(x(4)));
    fireEvent.pointerMove(svg, mouse(x(6)));
    // One day off the scheduled day 10: a drag reads the day itself.
    fireEvent.pointerMove(svg, mouse(x(11) - 11));
    expect(onChoose).not.toHaveBeenCalled();
    near(band(), [x(3.5), x(11.5)]);
    expect(header()).toHaveTextContent("Dec 5, 2026 to Dec 12, 2026");
    fireEvent.pointerUp(svg, mouse(x(11) - 11));
    // The click a browser sends after the release is not another choice.
    fireEvent.click(svg, { clientX: x(11) - 11 });
    expect(onChoose).toHaveBeenCalledTimes(1);
    expect(onChoose).toHaveBeenLastCalledWith({ start: "2026-12-05", end: "2026-12-12" });
    near(band(), [x(3.5), x(11.5)]);
    expect(screen.getByTestId("chart-day-card")).not.toHaveAttribute("data-pinned");

    // Right to left, past the chart's edge: held at the first day.
    fireEvent.pointerDown(svg, mouse(x(2)));
    fireEvent.pointerMove(svg, mouse(-40));
    fireEvent.pointerUp(svg, mouse(-40));
    expect(onChoose).toHaveBeenLastCalledWith({ start: "2026-12-01", end: "2026-12-03" });
    near(band(), [x(0), x(2.5)]);

    // The next click chooses one day again.
    click(svg, x(15));
    expect(onChoose).toHaveBeenLastCalledWith({ start: "2026-12-16", end: "2026-12-16" });
  });

  it("is a click while the pointer stays on its day, and drops a drag on Escape", () => {
    const { svg, onChoose } = chart();
    fireEvent.pointerDown(svg, mouse(x(4) - 5));
    fireEvent.pointerMove(svg, mouse(x(4) + 5));
    fireEvent.pointerUp(svg, mouse(x(4) + 5));
    fireEvent.click(svg, { clientX: x(4) + 5 });
    expect(onChoose).toHaveBeenLastCalledWith({ start: "2026-12-05", end: "2026-12-05" });

    onChoose.mockClear();
    fireEvent.pointerDown(svg, mouse(x(14)));
    fireEvent.pointerMove(svg, mouse(x(18)));
    fireEvent.keyDown(svg, { key: "Escape" });
    near(band(), [x(3.5), x(4.5)]);
    fireEvent.pointerUp(svg, mouse(x(18)));
    fireEvent.click(svg, { clientX: x(18) });
    expect(onChoose).not.toHaveBeenCalled();

    // Another button never drags.
    fireEvent.pointerDown(svg, { pointerType: "mouse", button: 2, clientX: x(14) });
    fireEvent.pointerMove(svg, mouse(x(18)));
    near(band(), [x(3.5), x(4.5)]);
  });

  it("chooses one day by touch and leaves a drag to scrolling", () => {
    const { svg, onChoose } = chart();
    fireEvent.pointerDown(svg, { pointerType: "touch", button: 0, clientX: x(4) });
    fireEvent.pointerMove(svg, { pointerType: "touch", clientX: x(8) });
    expect(band()).toBeNull();
    fireEvent.pointerCancel(svg, { pointerType: "touch" });
    expect(onChoose).not.toHaveBeenCalled();
    fireEvent.pointerDown(svg, { pointerType: "touch", button: 0, clientX: x(4) });
    fireEvent.pointerUp(svg, { pointerType: "touch", clientX: x(4) });
    fireEvent.click(svg, { clientX: x(4) });
    expect(onChoose).toHaveBeenLastCalledWith({ start: "2026-12-05", end: "2026-12-05" });
  });

  it("extends with Shift and the arrow keys, applied when Shift is released", () => {
    const { svg, onChoose } = chart();
    fireEvent.keyDown(svg, { key: "Home" });
    fireEvent.keyDown(svg, { key: "PageDown" }); // a week
    expect(header()).toHaveTextContent("2026-12-08");
    fireEvent.keyDown(svg, { key: "ArrowRight", shiftKey: true });
    fireEvent.keyDown(svg, { key: "ArrowRight", shiftKey: true });
    expect(header()).toHaveTextContent("Dec 8, 2026 to Dec 10, 2026");
    near(band(), [x(6.5), x(9.5)]);
    expect(onChoose).not.toHaveBeenCalled();
    fireEvent.keyUp(svg, { key: "Shift" });
    expect(onChoose).toHaveBeenLastCalledWith({ start: "2026-12-08", end: "2026-12-10" });

    // Again: the same end keeps moving, back over the first day too.
    for (let i = 0; i < 4; i++) fireEvent.keyDown(svg, { key: "ArrowLeft", shiftKey: true });
    fireEvent.keyUp(svg, { key: "Shift" });
    expect(onChoose).toHaveBeenLastCalledWith({ start: "2026-12-06", end: "2026-12-08" });

    // Escape clears the dates; Enter chooses the day being read, and again clears it.
    fireEvent.keyDown(svg, { key: "Escape" });
    fireEvent.keyDown(svg, { key: "Escape" });
    expect(onChoose).toHaveBeenLastCalledWith(null);
    expect(band()).toBeNull();
    fireEvent.keyDown(svg, { key: "End" });
    fireEvent.keyDown(svg, { key: "Enter" });
    expect(onChoose).toHaveBeenLastCalledWith({ start: "2026-12-31", end: "2026-12-31" });
    fireEvent.keyDown(svg, { key: "Enter" });
    expect(onChoose).toHaveBeenLastCalledWith(null);
  });

  it("draws the filter it is given: a range, an open end, days outside the period, and none", () => {
    const { unmount } = render(<Held initial={{ start: "2026-12-05", end: "2026-12-09" }} onChoose={vi.fn()} />);
    near(band(), [x(3.5), x(8.5)]);
    // A keyboard's Shift extends the days already chosen.
    const svg = screen.getByRole("img", { name: "Forecast" });
    fireEvent.keyDown(svg, { key: "ArrowRight", shiftKey: true });
    near(band(), [x(3.5), x(9.5)]);
    unmount();
    for (const [chosen, want] of [
      [{ start: "2026-12-21", end: "" }, [x(19.5), x(30)]],
      [{ start: "", end: "2026-12-03" }, [x(0), x(2.5)]],
      [{ start: "2026-11-01", end: "2026-12-03" }, [x(0), x(2.5)]],
      [{ start: "2026-10-01", end: "2026-10-31" }, null],
      [{ start: "2026-12-09", end: "2026-12-05" }, null],
    ] as const) {
      const view = render(<Held initial={chosen} onChoose={vi.fn()} />);
      if (want) near(band(), [...want]);
      else expect(band()).toBeNull();
      view.unmount();
    }
  });

  it("lets go of a kept day when the dates are cleared elsewhere, and keeps the dates on a click elsewhere", () => {
    const { svg, onChoose } = chart();
    click(svg, x(10));
    const dayCard = screen.getByTestId("chart-day-card");
    expect(dayCard).toHaveAttribute("data-pinned", "true");
    fireEvent.click(screen.getByRole("button", { name: "Clear dates" }));
    expect(dayCard).not.toHaveAttribute("data-pinned");
    expect(band()).toBeNull();

    click(svg, x(10));
    fireEvent.pointerDown(document.body);
    expect(dayCard).not.toHaveAttribute("data-pinned");
    near(band(), [x(9.5), x(10.5)]);
    expect(onChoose).toHaveBeenLastCalledWith({ start: "2026-12-11", end: "2026-12-11" });
  });

  it("keeps a narrow day's band wide enough to see", () => {
    const year = Array.from({ length: 366 }, (_, i) => ({
      date: new Date(Date.UTC(2026, 0, 1 + i)).toISOString().slice(0, 10),
      balance: "10.00",
    }));
    render(
      <TrendChart points={year} currency="USD" label="Year" drawKey="y" onChoose={vi.fn()}
        chosen={{ start: "2026-07-01", end: "2026-07-01" }} />,
    );
    const [left, right] = band()!;
    expect(right - left).toBeCloseTo(6, 5);
  });
});
