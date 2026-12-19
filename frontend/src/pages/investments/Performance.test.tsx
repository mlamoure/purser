import { useState } from "react";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { apiMock, mockApi, ok, type CallInit } from "../../test/api";
import { performanceOut, priceStatusOut } from "../../test/fixtures";
import { renderWithProviders } from "../../test/render";
import { meQuery } from "../../lib/me";
import { focusTip } from "../../test/tooltip";
import type { PerformanceView } from "../../lib/performance";
import { PerformanceTab } from "./Performance";
import { pickedItem } from "../../agent-ui/Pickable";

/** The tab with its view state held here, as Investments holds it. */
function Harness({ initial = {}, onAllocation }: { initial?: Partial<PerformanceView>; onAllocation?: () => void }) {
  const [view, setView] = useState<PerformanceView>({
    period: "1y", start: "", end: "", custom: false, benchmarks: null, ...initial,
  });
  return <PerformanceTab scope={{}} view={view} onChange={(change) => setView((v) => ({ ...v, ...change }))}
    scopeName="All accounts" onAllocation={onAllocation} />;
}

const ROWS = {
  account: [
    { kind: "account", key: "a-1", name: "Example Brokerage", start_value: "6000.0000", money_added: "4000.0000",
      joined: "0", gain: "900.0000", end_value: "10900.0000", return: { value: "10.20", basis: "whole_period" },
      vs_benchmark_points: "0.80" },
    { kind: "account", key: "a-2", name: "Example IRA", since: "2026-03-02", start_value: "0.0000", money_added: "2000.0000",
      joined: "4000.0000", gain: "334.5600", end_value: "6334.5600", return: { value: "5.10", basis: "whole_period" },
      vs_benchmark_points: "-4.30" },
  ],
  holding: [
    { kind: "holding", key: "ACME", name: "Example Index Fund", account_id: "a-1", start_value: "9000.0000", money_added: "5000.0000", gain: "1300.0000",
      end_value: "15300.0000", return: { value: "9.90", basis: "whole_period" }, vs_benchmark_points: "0.50" },
    { kind: "holding", key: "Example Stable Value Trust", name: "Example Stable Value Trust", account_id: "a-1",
      start_value: "1000.0000", money_added: "0.0000", gain: "20.0000", end_value: "1020.0000",
      return: { value: "2.00", basis: "whole_period" }, vs_benchmark_points: "-7.40" },
    { kind: "holding", key: "NEWCO", name: "NEWCO", account_id: null, start_value: "0.0000", money_added: "500.0000", gain: "0.0000",
      end_value: "500.0000", return: null, reason: "no_total_return" },
    { kind: "other", key: "other", name: "Cash and other", start_value: "1000.0000", money_added: "500.0000",
      gain: "-65.4400", end_value: "1434.5600", return: null },
  ],
  asset_class: [
    { kind: "asset_class", key: "us_stocks", name: "US stocks", start_value: "8000.0000", money_added: "3000.0000",
      gain: "1000.0000", end_value: "12000.0000", return: { value: "9.80", basis: "whole_period" }, vs_benchmark_points: "0.40" },
    { kind: "asset_class", key: "cash", name: "Cash", start_value: "2000.0000", money_added: "3000.0000",
      gain: "234.5600", end_value: "5234.5600", return: null },
  ],
  tax_treatment: [
    { kind: "tax_treatment", key: "tax_deferred", name: "tax_deferred", start_value: "4000.0000", money_added: "2000.0000",
      gain: "334.5600", end_value: "6334.5600", return: { value: "5.10", basis: "whole_period" }, vs_benchmark_points: "-4.30" },
  ],
} as const;

function routes(main = performanceOut()) {
  mockApi({
    "GET /prices/status": ok(priceStatusOut()),
    "GET /investments/performance": (init: CallInit) => {
      const by = init.params?.query?.breakdown as keyof typeof ROWS | undefined;
      const none = (init.params?.query?.benchmark as string[] | undefined)?.includes("none");
      const answer = none ? { ...main, benchmarks: [] } : main;
      return ok(by ? { ...answer, series: [], rows: ROWS[by] } : answer);
    },
  });
}

const calls = () => apiMock.GET.mock.calls.filter(([path]) => path === "/investments/performance").map(([, init]) => init?.params?.query);
const lastMain = () => calls().filter((q) => q?.chart).at(-1);
const lastBreakdown = () => calls().filter((q) => q?.breakdown).at(-1);
const rowOf = (text: string) => screen.getAllByRole("row").find((r) => r.textContent?.includes(text))!;

describe("Performance tab (#1344)", () => {
  it("shows the three tiles, each one figure and one short line", async () => {
    routes();
    renderWithProviders(<Harness />, { route: "/investments?tab=performance" });
    const tiles = await screen.findByRole("region", { name: "Summary" });
    expect(tiles).toHaveTextContent("Your gain+$1,234.56after $6,000.00 you added");
    expect(tiles).toHaveTextContent("Your return8.12%on the money you had invested");
    expect(tiles).toHaveTextContent("S&P 500 (SPY)9.4%you did 1.28 points worse");
    expect(lastMain()).toEqual({ period: "1y", chart: true });
  });

  it("says where the change came from, in the server's rows", async () => {
    routes();
    renderWithProviders(<Harness />);
    const steps = await screen.findByRole("region", { name: "Where the change came from" });
    expect(steps).toHaveTextContent("Value on Nov 20, 2025$10,000.00");
    expect(steps).toHaveTextContent("Money you added, less withdrawals+$6,000.00");
    expect(steps).toHaveTextContent("Market gain+$1,036.56");
    expect(steps).toHaveTextContent("Dividends and other income+$210.00");
    expect(steps).toHaveTextContent("Fees-$12.00");
    expect(steps).toHaveTextContent("Value on Nov 20, 2026$17,234.56");
    expect(steps).not.toHaveTextContent("joined");
  });

  it("breaks the period down by account, by holding and by tax type", async () => {
    routes();
    const { user } = renderWithProviders(<Harness />);
    expect(await screen.findByRole("link", { name: "Example Brokerage" })).toHaveAttribute("href", "/accounts/a-1");
    expect(lastBreakdown()).toEqual({ period: "1y", breakdown: "account" });
    const ira = rowOf("Example IRA");
    expect(ira).toHaveTextContent("since Mar 2026");
    expect(ira).toHaveTextContent("+$4,000.00 joined");
    expect(ira).toHaveTextContent("-4.3 pts");
    expect(screen.getByRole("columnheader", { name: "vs SPY" })).toBeInTheDocument();
    const total = rowOf("Total");
    expect(total).toHaveTextContent("$10,000.00");
    expect(total).toHaveTextContent("+$1,234.56");
    expect(total).toHaveTextContent("-1.28 pts");
    expect(total).toHaveTextContent("$17,234.56");

    await user.click(screen.getByRole("button", { name: "By holding" }));
    await waitFor(() => expect(lastBreakdown()).toEqual({ period: "1y", breakdown: "holding" }));
    expect(await screen.findByText("Cash and other")).toBeInTheDocument();
    // A holding one account holds opens its page; its name beside it.
    expect(screen.getByRole("link", { name: "ACME" })).toHaveAttribute("href", "/accounts/a-1/holdings/ACME");
    expect(rowOf("ACME")).toHaveTextContent("Example Index Fund");
    // A ticker in monospace; a fund's description in the page's font (#1345).
    expect(screen.getByRole("link", { name: "ACME" })).toHaveClass("font-mono");
    expect(screen.getByRole("link", { name: "Example Stable Value Trust" })).not.toHaveClass("font-mono");
    expect(screen.queryByRole("link", { name: "NEWCO" })).not.toBeInTheDocument();
    expect(await focusTip(within(rowOf("NEWCO")).getAllByText("—")[0])).toHaveTextContent("no dividend data for a day");

    await user.click(screen.getByRole("button", { name: "By tax type" }));
    expect(await screen.findByText("Tax-deferred")).toBeInTheDocument();
  });

  it("breaks the period down by asset class, the rest of the scope in Cash (#1345)", async () => {
    routes();
    const { user } = renderWithProviders(<Harness />);
    await screen.findByRole("table", { name: "Who did the work" });
    await user.click(screen.getByRole("button", { name: "By asset class" }));
    await waitFor(() => expect(lastBreakdown()).toEqual({ period: "1y", breakdown: "asset_class" }));
    const us = await screen.findByRole("row", { name: /^US stocks/ });
    expect(us).toHaveTextContent("+$1,000.00");
    expect(us).toHaveTextContent("9.8%");
    expect(us).toHaveTextContent("+0.4 pts");
    expect(us).toHaveTextContent("$12,000.00");
    // Cash has no return of its own, so nothing to compare.
    const cash = rowOf("Cash");
    expect(cash).toHaveTextContent("$5,234.56");
    expect(cash).not.toHaveTextContent("pts");
    expect(screen.queryByText("Cash and other")).not.toBeInTheDocument();
    expect(anchorAt(us)).toMatchObject({ kind: "performance_breakdown", by: "asset_class", row: "us_stocks" });
    expect(pickedItem(us.closest<HTMLElement>("[data-agent-pickable]")!)?.label).toBe("US stocks · By asset class");
  });

  it("shows a loading state while a breakdown is read", async () => {
    let release: () => void = () => {};
    const pending = new Promise<void>((resolve) => { release = resolve; });
    mockApi({
      "GET /prices/status": ok(priceStatusOut()),
      "GET /investments/performance": async (init: CallInit) => {
        const by = init.params?.query?.breakdown as keyof typeof ROWS | undefined;
        if (by === "holding") await pending;
        return ok(by ? { ...performanceOut(), rows: ROWS[by] } : performanceOut());
      },
    });
    const { user } = renderWithProviders(<Harness />);
    await screen.findByRole("link", { name: "Example Brokerage" });
    await user.click(screen.getByRole("button", { name: "By holding" }));
    expect(await screen.findByText("Loading the holdings…")).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "Example Brokerage" })).not.toBeInTheDocument();
    release();
    expect(await screen.findByText("Cash and other")).toBeInTheDocument();
  });

  it("reads a custom period, and an end date alone as the period as of that day", async () => {
    routes();
    const { user } = renderWithProviders(<Harness />);
    await screen.findByRole("region", { name: "Summary" });
    await user.click(screen.getByRole("button", { name: "Custom" }));
    fireEvent.change(screen.getByLabelText("To"), { target: { value: "2026-06-30" } });
    await waitFor(() => expect(lastMain()).toEqual({ period: "1y", end: "2026-06-30", chart: true }));
    expect(screen.getByRole("button", { name: "1Y" })).toHaveAttribute("aria-pressed", "true");
    fireEvent.change(screen.getByLabelText("From"), { target: { value: "2026-01-01" } });
    await waitFor(() => expect(lastMain()).toEqual({ start: "2026-01-01", end: "2026-06-30", chart: true }));
    expect(screen.getByRole("button", { name: "1Y" })).toHaveAttribute("aria-pressed", "false");
    expect(screen.getByText("Nov 21, 2025 – Nov 20, 2026")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "3M" }));
    await waitFor(() => expect(lastMain()).toEqual({ period: "3m", end: "2026-06-30", chart: true }));
  });

  it("compares with up to two benchmarks, or none", async () => {
    routes();
    const { user } = renderWithProviders(<Harness />);
    await screen.findByRole("region", { name: "Summary" });
    await user.click(screen.getByRole("button", { name: "Add" }));
    await user.click(await screen.findByRole("menuitem", { name: "Total US market (VTI)" }));
    await waitFor(() => expect(lastMain()).toEqual({ period: "1y", benchmark: ["SPY", "VTI"], chart: true }));
    expect(screen.queryByRole("button", { name: "Add" })).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Stop comparing with VTI" }));
    await user.click(screen.getByRole("button", { name: "Stop comparing with SPY" }));
    await waitFor(() => expect(lastMain()).toEqual({ period: "1y", benchmark: ["none"], chart: true }));
    await waitFor(() => expect(lastBreakdown()).toEqual({ period: "1y", benchmark: ["none"], breakdown: "account" }));
    const tiles = screen.getByRole("region", { name: "Summary" });
    expect(tiles).toHaveTextContent("Against the market—add something to compare with");
    await waitFor(() => expect(tiles).not.toHaveTextContent("SPY"));
    expect(screen.getByRole("columnheader", { name: "vs benchmark" })).toBeInTheDocument();
  });

  it("switches the chart to Growth %, labelled with the investment return", async () => {
    routes();
    const { user } = renderWithProviders(<Harness />);
    const chart = await screen.findByRole("region", { name: "Chart" });
    expect(within(chart).getByText("Starting value plus money added")).toBeInTheDocument();
    expect(within(chart).getByText("S&P 500 (SPY), same deposits")).toBeInTheDocument();
    expect(within(chart).getByTestId("chart-line-put-in")).toBeInTheDocument();
    expect(within(chart).getByTestId("chart-line-benchmark-0")).toHaveAttribute("stroke", "var(--chart-benchmark-1)");
    await user.click(within(chart).getByRole("button", { name: "Growth %" }));
    expect(within(chart).getByText("Your investments +7.5%")).toBeInTheDocument();
    expect(within(chart).getByText("S&P 500 (SPY) +9.4%")).toBeInTheDocument();
    expect(within(chart).queryByTestId("chart-line-put-in")).not.toBeInTheDocument();
    expect(within(chart).queryByTestId("chart-gap")).not.toBeInTheDocument();
    // The axis reads in percent, from the server's fractions (the high is SPY's).
    expect(within(chart).getByRole("img")).toHaveTextContent("+9.4%");
  });

  it("says why a return is unknown", async () => {
    routes(performanceOut({
      figures: { ...performanceOut().figures!, your_return: { value: null, basis: "whole_period", reason: "nothing_invested" } },
    }));
    renderWithProviders(<Harness />);
    const tiles = await screen.findByRole("region", { name: "Summary" });
    expect(await focusTip(within(tiles).getAllByText("—")[0])).toHaveTextContent("nothing was invested");
  });

  it("gives a hovered day's value, what was put in and the gain, all from the series", async () => {
    routes();
    renderWithProviders(<Harness />);
    const chart = await screen.findByRole("img", { name: /Your investments' value/ });
    fireEvent.keyDown(chart, { key: "Home" });
    fireEvent.keyDown(chart, { key: "ArrowRight" });
    // The card is visual only (the live header row speaks the day).
    const card = (await screen.findByText("May 20, 2026", { selector: "caption" })).closest("table")!;
    expect(card).toHaveTextContent("Value$13,500.00");
    expect(card).toHaveTextContent("Starting value plus money added$13,000.00");
    expect(card).toHaveTextContent("Gain+$500.00");
    expect(card).toHaveTextContent("S&P 500 (SPY)$13,600.00");
  });

  it("dims every figure of the last answer while the next period loads", async () => {
    let release: () => void = () => {};
    const pending = new Promise<void>((resolve) => { release = resolve; });
    const threeMonths = performanceOut({
      period: { start: "2026-08-21", end: "2026-11-20", opening_date: "2026-08-20", yearly: false },
      figures: { ...performanceOut().figures!, gain: "321.0000" },
    });
    mockApi({
      "GET /prices/status": ok(priceStatusOut()),
      "GET /investments/performance": async (init: CallInit) => {
        const q = init.params?.query ?? {};
        if (q.period === "3m") {
          await pending;
          return ok(q.breakdown ? { ...threeMonths, rows: ROWS.account } : threeMonths);
        }
        return ok(q.breakdown ? { ...performanceOut(), rows: ROWS.account } : performanceOut());
      },
    });
    const { user } = renderWithProviders(<Harness />);
    const tiles = await screen.findByRole("region", { name: "Summary" });
    expect(tiles).not.toHaveAttribute("aria-busy");
    await user.click(screen.getByRole("button", { name: "3M" }));
    // The old figures stay, dimmed and busy, under the new chip.
    expect(screen.getByRole("button", { name: "3M" })).toHaveAttribute("aria-pressed", "true");
    expect(tiles).toHaveAttribute("aria-busy", "true");
    expect(tiles).toHaveClass("opacity-50");
    expect(tiles).toHaveTextContent("+$1,234.56");
    expect(screen.getByRole("region", { name: "Where the change came from" }).querySelector("[data-stale]")).not.toBeNull();
    expect(screen.getByText("Nov 21, 2025 – Nov 20, 2026").parentElement).toHaveClass("opacity-50");
    expect(rowOf("Total").closest("tfoot")).toHaveAttribute("aria-busy", "true");
    expect(screen.getByRole("img", { name: /Your investments' value/ })).toHaveAttribute("data-stale", "true");
    release();
    await waitFor(() => expect(tiles).toHaveTextContent("+$321.00"));
    expect(tiles).not.toHaveAttribute("aria-busy");
    expect(tiles).not.toHaveClass("opacity-50");
  });

  it("reads a group's accounts", async () => {
    routes();
    renderWithProviders(<PerformanceTab scope={{ group: "retirement" }} onChange={() => {}}
      view={{ period: "1y", start: "", end: "", custom: false, benchmarks: null }} />);
    await screen.findByRole("region", { name: "Summary" });
    expect(lastMain()).toEqual({ group: "retirement", period: "1y", chart: true });
    await waitFor(() => expect(lastBreakdown()).toEqual({ group: "retirement", period: "1y", breakdown: "account" }));
  });

  it("labels a zero gain in neutral, neither green nor red", async () => {
    routes(performanceOut({ figures: { ...performanceOut().figures!, gain: "0.0000" } }));
    renderWithProviders(<Harness />);
    const chart = await screen.findByRole("region", { name: "Chart" });
    const label = within(chart).getByTestId("chart-gap").querySelector("text")!;
    expect(label).toHaveTextContent("$0 gain");
    expect(label).toHaveAttribute("fill", "var(--color-foreground)");
    expect(within(screen.getByRole("region", { name: "Summary" })).getByText("$0.00").closest("span")).not.toHaveClass("text-success");
  });
});


/** The anchor registered on the pickable element around `node`. */
const anchorAt = (node: Element) => {
  const element = node.closest<HTMLElement>("[data-agent-pickable]");
  return element ? pickedItem(element)?.anchor : undefined;
};

describe("Ask your agent on the Performance tab (#1344 E)", () => {
  it("makes each tile a figure with the scope, period and benchmarks asked for", async () => {
    routes();
    renderWithProviders(<Harness initial={{ period: "3y", benchmarks: ["SPY", "VT"] }} />);
    const tiles = await screen.findByRole("region", { name: "Summary" });
    expect(anchorAt(within(tiles).getByText("Your gain"))).toEqual(
      { kind: "figure", figure: "your_gain", period: "3y", benchmark: ["SPY", "VT"] });
    expect(anchorAt(within(tiles).getByText("Your return"))).toMatchObject({ figure: "your_return" });
    expect(anchorAt(within(tiles).getByText("S&P 500 (SPY)"))).toMatchObject({ figure: "benchmark_return" });
  });

  it("makes the chart a pick with its mode, and the breakdown and each row of it", async () => {
    routes();
    const { user } = renderWithProviders(<Harness initial={{ start: "2026-01-01", end: "2026-06-30", custom: true }} />);
    const chart = await screen.findByRole("region", { name: "Chart" });
    expect(anchorAt(chart)).toMatchObject({
      kind: "chart", chart: "investment_performance", mode: "value",
      range: { start: "2025-11-21", end: "2026-11-20" },
    });
    await user.click(within(chart).getByRole("button", { name: "Growth %" }));
    expect(anchorAt(chart)).toMatchObject({ mode: "growth", series: ["your investments", "SPY"] });

    const steps = screen.getByRole("region", { name: "Where the change came from" });
    expect(anchorAt(steps)).toEqual({
      kind: "performance_breakdown", by: "steps", period: "1y", start: "2026-01-01", end: "2026-06-30",
    });
    expect(anchorAt(within(steps).getByText("Market gain"))).toMatchObject({ by: "steps", row: "market" });

    await screen.findByRole("link", { name: "Example Brokerage" });
    expect(anchorAt(screen.getByRole("region", { name: "Breakdown" }))).toMatchObject({ by: "account" });
    expect(anchorAt(rowOf("Example IRA"))).toMatchObject({ kind: "performance_breakdown", by: "account", row: "a-2" });
  });

  it("asks the breakdown about the first benchmark only, as its table shows", async () => {
    routes();
    renderWithProviders(<Harness initial={{ benchmarks: ["SPY", "VT"] }} />);
    await screen.findByRole("link", { name: "Example Brokerage" });
    expect(anchorAt(rowOf("Example IRA"))).toMatchObject({ benchmark: ["SPY"] });
    expect(anchorAt(screen.getByRole("region", { name: "Where the change came from" })))
      .toMatchObject({ benchmark: ["SPY", "VT"] });
  });
});

describe("Your target mix as a benchmark (#1347, decision 374)", () => {
  const SPY = performanceOut().benchmarks[0];
  const MIX = {
    symbol: "mix:target", name: "Your target mix", note: "today's target applied to the whole period",
    legs: [{ class: "us_stocks", weight: "60", symbol: "VTI" }, { class: "bonds", weight: "40", symbol: "BND" }],
    price_only: false, as_of: "2026-11-19", end_value: "17300.0000", gain: "1300.0000",
    return: { value: "8.70", basis: "whole_period" }, difference_points: "-0.58", difference_value: "-65.4400",
  };
  const NOTE = "60% VTI, 40% BND; today's target applied to the whole period";
  const blank = (over: object) => ({
    symbol: "mix:target", name: "Your target mix", note: "today's target applied to the whole period", legs: [],
    price_only: false, as_of: null, ...over,
  });

  it("is offered after the configured symbols, and asked for by its token", async () => {
    routes();
    const { user } = renderWithProviders(<Harness />);
    await screen.findByRole("region", { name: "Summary" });
    await user.click(screen.getByRole("button", { name: "Add" }));
    const items = (await screen.findAllByRole("menuitem")).map((i) => i.textContent);
    expect(items).toEqual(["Total US market (VTI)", "Your target mix"]);
    await user.click(screen.getByRole("menuitem", { name: "Your target mix" }));
    await waitFor(() => expect(lastMain()).toEqual({ period: "1y", benchmark: ["SPY", "mix:target"], chart: true }));
  });

  it("names its legs and today's target when it has figures, and leaves the rows blank", async () => {
    routes(performanceOut({ benchmarks: [MIX] as never }));
    renderWithProviders(<Harness initial={{ benchmarks: ["mix:target"] }} />);
    const tiles = await screen.findByRole("region", { name: "Summary" });
    expect(tiles).toHaveTextContent("Your target mix8.7%you did 0.58 points worse");
    expect(screen.getByRole("note", { name: "Your target mix" })).toHaveTextContent(`Your target mix: ${NOTE}.`);
    // The chip's hover says the same.
    expect(await focusTip(screen.getByText("Your target mix", { selector: "[data-chip] *" }))).toHaveTextContent(NOTE);
    expect(await screen.findByRole("columnheader", { name: "vs Your target mix" })).toBeInTheDocument();
    const row = await waitFor(() => rowOf("Example Brokerage"));
    // One line under the table says why the rows have no points; no hover per row.
    const dash = within(row).getAllByText("—").at(-1)!;
    expect(dash).not.toHaveAttribute("tabindex");
    const breakdown = screen.getByRole("region", { name: "Breakdown" });
    expect(within(breakdown).getByRole("note")).toHaveTextContent(
      "The target mix compares the whole scope, not each row.",
    );
    // The scope's own figure stays in the total.
    expect(rowOf("Total")).toHaveTextContent("-0.58 pts");
  });

  it("with no target for the scope, says so and opens the Allocation tab", async () => {
    let opened = 0;
    routes(performanceOut({ benchmarks: [blank({ reason: "no_target" })] as never }));
    const { user } = renderWithProviders(<Harness initial={{ benchmarks: ["mix:target"] }} onAllocation={() => { opened += 1; }} />);
    const note = await screen.findByRole("note", { name: "Your target mix" });
    expect(note).toHaveTextContent("No target mix for All accounts.");
    expect(note).not.toHaveTextContent("today's target");
    await user.click(within(note).getByRole("button", { name: "Set one on the Allocation tab" }));
    expect(opened).toBe(1);
  });

  it("leaves a benchmark with no figures out of the chart's legend", async () => {
    const pending = { ...SPY, symbol: "VTI", end_value: null, gain: null, return: null, difference_points: null,
      difference_value: null, reason: "pending" };
    routes(performanceOut({ benchmarks: [blank({ reason: "no_target" }), pending] as never }));
    renderWithProviders(<Harness initial={{ benchmarks: ["mix:target", "VTI"] }} />);
    const chart = await screen.findByRole("region", { name: "Chart" });
    expect(chart).not.toHaveTextContent("Your target mix");
    expect(chart).not.toHaveTextContent("Total US market (VTI)");
    expect(chart).toHaveTextContent("Starting value plus money added");
  });

  it("keeps a benchmark's colour when the one before it has no figures", async () => {
    // Each day carries the target mix's empty pair first, then SPY's.
    const series = performanceOut().series.map((p) => ({ ...p, benchmarks: [[null, null], ...p.benchmarks] }));
    routes(performanceOut({ benchmarks: [blank({ reason: "no_target" }), SPY], series } as never));
    renderWithProviders(<Harness initial={{ benchmarks: ["mix:target", "SPY"] }} />);
    const chart = await screen.findByRole("region", { name: "Chart" });
    expect(chart).not.toHaveTextContent("Your target mix");
    expect(within(chart).getByText("S&P 500 (SPY), same deposits")).toBeInTheDocument();
    expect(within(chart).getByTestId("chart-line-benchmark-1")).toHaveAttribute("stroke", "var(--chart-benchmark-2)");
  });

  it("names a class with no ETF: an admin is sent to Market data, anyone else to an admin", async () => {
    const missing = blank({
      reason: "no_class_benchmark",
      legs: [{ class: "us_stocks", weight: "90", symbol: "VTI" }, { class: "commodities", weight: "10", symbol: null }],
    });
    routes(performanceOut({ benchmarks: [missing] as never }));
    const admin = renderWithProviders(<Harness initial={{ benchmarks: ["mix:target"] }} />);
    admin.queryClient.setQueryData(meQuery.queryKey, { scopes: ["read", "write", "admin"] } as never);
    const note = await screen.findByRole("note", { name: "Your target mix" });
    await waitFor(() => expect(note).toHaveTextContent("Set an ETF for Commodities in Settings → Market data."));
    expect(within(note).getByRole("link", { name: "Settings → Market data" })).toHaveAttribute("href", "/settings/market-data");
    admin.unmount();
    const member = renderWithProviders(<Harness initial={{ benchmarks: ["mix:target"] }} />);
    member.queryClient.setQueryData(meQuery.queryKey, { scopes: ["read"] } as never);
    const told = await screen.findByRole("note", { name: "Your target mix" });
    await waitFor(() => expect(told).toHaveTextContent(
      "No ETF is set for Commodities: ask an admin to set one in Settings → Market data.",
    ));
    expect(within(told).queryByRole("link")).not.toBeInTheDocument();
  });

  it("says a figure below the scope has no comparison against it", async () => {
    routes(performanceOut({ benchmarks: [blank({ reason: "scope_only" }), SPY] as never }));
    renderWithProviders(<Harness initial={{ benchmarks: ["mix:target", "SPY"] }} />);
    const note = await screen.findByRole("note", { name: "Your target mix" });
    expect(note).toHaveTextContent("Your target mix compares a whole scope, not a row, a holding or a lot.");
  });
});
