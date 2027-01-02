import { useState } from "react";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import type { components } from "../api/schema";
import { chartDefaults, readRanges, type ChartRanges } from "../lib/accountChart";
import { apiMock, fail, mockApi, ok, type CallInit } from "../test/api";
import { accountOut, balanceChartOut, chartEvent } from "../test/fixtures";
import { shownText, spokenText } from "../test/a11y";
import { focusTip } from "../test/tooltip";
import { renderWithProviders } from "../test/render";
import { BalanceCard, trimZeros } from "./BalanceCard";
import type { ChartDays } from "./TrendChart";

type AccountOut = ReturnType<typeof accountOut>;
type ChartOut = components["schemas"]["BalanceChartOut"];
type EventOut = NonNullable<components["schemas"]["BalanceChartPointOut"]["events"]>[number];

const ROUTE = "GET /accounts/{account_id}/charts/balance";

/** The card as the page holds it: ranges in state, from the type's defaults. */
function Harness({
  account,
  initial,
  onDatesChange,
}: {
  account: AccountOut;
  initial?: ChartRanges;
  onDatesChange?: (dates: ChartDays | null) => void;
}) {
  const [ranges, setRanges] = useState<ChartRanges>(initial ?? chartDefaults(account));
  return <BalanceCard account={account} ranges={ranges} onRangesChange={setRanges} onDatesChange={onDatesChange} />;
}

/** The (history, forecast) each chart read asked for. */
const chartCalls = () =>
  apiMock.GET.mock.calls
    .filter(([path]) => path === "/accounts/{account_id}/charts/balance")
    .map(([, init]) => {
      const query = (init as { params: { query: { history: string; forecast?: number } } }).params.query;
      return [query.history, query.forecast ?? null];
    });

/** The default read, with the history window and forecast it was asked for. */
const answer = (init: CallInit, over: Partial<ChartOut> = {}) => {
  const query = (init.params?.query ?? {}) as { history?: string; forecast?: number };
  const days = query.forecast ?? null;
  return ok(
    balanceChartOut({
      forecast: days == null ? null : undefined,
      over: { history: query.history as ChartOut["history"], forecast: days, ...over },
    }),
  );
};

describe("BalanceCard ranges and defaults (#1144)", () => {
  it("opens a checking account at 3 months back and 30 days ahead, in one read", async () => {
    mockApi({ [ROUTE]: (init) => answer(init) });
    renderWithProviders(<Harness account={accountOut()} />);

    expect(await screen.findByText("In 30 days")).toBeInTheDocument();
    expect(chartCalls()).toEqual([["3m", 30]]);
    const historyGroup = screen.getByRole("group", { name: "History" });
    expect(within(historyGroup).getByRole("button", { name: "3M" })).toHaveAttribute("aria-pressed", "true");
    const forecastGroup = screen.getByRole("group", { name: "Forecast" });
    expect(within(forecastGroup).getByRole("button", { name: "30d" })).toHaveAttribute("aria-pressed", "true");
    expect(within(forecastGroup).getAllByRole("button").map((b) => b.textContent)).toEqual(["Off", "30d", "90d", "1Y"]);
  });

  it("opens a brokerage account at a year with a 30-day forecast", async () => {
    mockApi({ [ROUTE]: (init) => answer(init) });
    renderWithProviders(<Harness account={accountOut({ type: "brokerage" })} />);

    expect(await screen.findByText("Change, past year")).toBeInTheDocument();
    expect(await screen.findByText("In 30 days")).toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "6M" }));
    expect(await screen.findByText("Change, past 6 months")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "90d" }));
    expect(await screen.findByText("In 90 days")).toBeInTheDocument();
    expect(chartCalls()).toEqual([["1y", 30], ["6m", 30], ["6m", 90]]);
  });

  it("offers no forecast on a closed account", async () => {
    mockApi({ [ROUTE]: (init) => answer(init) });
    renderWithProviders(<Harness account={accountOut({ closed_at: "2026-11-02T00:00:00Z" })} />);

    expect(await screen.findByText("Change, past 3 months")).toBeInTheDocument();
    expect(screen.getByRole("group", { name: "History" })).toBeInTheDocument();
    expect(screen.queryByRole("group", { name: "Forecast" })).not.toBeInTheDocument();
    expect(chartCalls()).toEqual([["3m", null]]);
  });
});

describe("BalanceCard at Today (#1144)", () => {
  it("draws the read's Today point where the solid line meets the dashed one", async () => {
    // The server's Today point is the forecast's opening balance (170), not
    // the history's own as-of-today figure.
    const chart = balanceChartOut({
      history: [["2026-11-01", "100.0000"], ["2026-11-02", "250.0000"], ["2026-11-03", "170.0000"]],
      forecast: [{ date: "2026-11-03", value: "170.0000" }, { date: "2026-11-04", value: "170.0000" }],
      lowest: 0,
    });
    mockApi({ [ROUTE]: ok(chart) });
    renderWithProviders(<Harness account={accountOut()} />);

    const img = await screen.findByRole("img", { name: /\$170\.00 today/ });
    img.focus();
    fireEvent.keyDown(img, { key: "Home" });
    fireEvent.keyDown(img, { key: "ArrowRight" });
    fireEvent.keyDown(img, { key: "ArrowRight" });
    const row = screen.getByTestId("chart-header");
    expect(within(row).getByText("$170.00")).toBeInTheDocument();
    expect(within(row).getByText("Nov 3, 2026")).toBeInTheDocument();
    const solid = screen.getByTestId("chart-line").getAttribute("d")!;
    const dashed = screen.getByTestId("chart-projected").getAttribute("d")!;
    expect(dashed.startsWith(`M${solid.match(/([\d.]+,[\d.]+)$/)![1]}`)).toBe(true);
  });

  it("shows today's due and overdue events as day 0's step", async () => {
    const chart = balanceChartOut({
      forecast: [
        { date: "2026-11-03", value: "140.0000", events: [chartEvent("Phone", "-60.0000", { overdue: true })] },
        { date: "2026-11-04", value: "140.0000" },
      ],
      lowest: 0,
    });
    mockApi({ [ROUTE]: ok(chart) });
    renderWithProviders(<Harness account={accountOut()} />);

    const img = await screen.findByRole("img", { name: /\$200\.00 today/ });
    img.focus();
    fireEvent.keyDown(img, { key: "End" });
    fireEvent.keyDown(img, { key: "ArrowLeft" });
    const row = screen.getByTestId("chart-header");
    expect(within(row).getByText("$140.00")).toBeInTheDocument();
    expect(within(row).getByText("Nov 3, 2026, forecast, 1 scheduled")).toBeInTheDocument();
    const dayCard = screen.getByTestId("chart-day-card");
    expect(dayCard).toHaveTextContent("Balance after$140.00");
    expect(within(dayCard).getByText("Phone")).toBeInTheDocument();
    expect(within(dayCard).getByText("overdue")).toBeInTheDocument();
    expect(within(dayCard).getByText("−$60.00")).toBeInTheDocument();
  });
});

describe("BalanceCard scheduled days (#1442)", () => {
  it("lists the day's occurrences by payee with the register's signed amount, in the card and for a screen reader", async () => {
    const chart = balanceChartOut({
      forecast: [
        { date: "2026-11-03", value: "200.0000" },
        {
          date: "2026-11-04",
          value: "80.0000",
          events: [
            chartEvent("Rent for November", "-100.0000", {
              payee: "Example Landlord",
              schedule_id: "s-1",
              occurrence_date: "2026-11-04",
              transaction_id: "t-1",
            }),
            chartEvent("Savings", "-20.0000", { schedule_id: "s-2", occurrence_date: "2026-11-04", projected: true }),
          ],
        },
        { date: "2026-11-05", value: "480.0000", events: [chartEvent("Example Employer", "400.0000", { payee: "Example Employer" })] },
      ],
    });
    mockApi({ [ROUTE]: ok(chart) });
    renderWithProviders(<Harness account={accountOut()} onDatesChange={() => {}} />);

    const img = await screen.findByRole("img", { name: /Press \[ and \] to jump between scheduled days/ });
    img.focus();
    fireEvent.keyDown(img, { key: "]" });
    const row = screen.getByTestId("chart-header");
    expect(within(row).getByText("Nov 4, 2026, forecast, 2 scheduled")).toBeInTheDocument();
    const dayCard = screen.getByTestId("chart-day-card");
    // The payee where there is one, its description under it when that says
    // something else; a transfer has no payee and keeps its description.
    expect(within(dayCard).getByText("Example Landlord")).toBeInTheDocument();
    expect(within(dayCard).getByText("Rent for November")).toHaveClass("text-muted-foreground");
    expect(within(dayCard).getByText("Savings")).toBeInTheDocument();
    expect(within(dayCard).getAllByText("Savings")).toHaveLength(1);
    expect(within(dayCard).getByText("−$100.00")).toBeInTheDocument();
    // The same words for a screen reader, in the live row.
    expect(
      within(row).getByText(
        "Balance after $80.00. 2 scheduled transactions: Example Landlord, Rent for November −$100.00; Savings −$20.00.",
      ),
    ).toHaveClass("sr-only");

    fireEvent.keyDown(img, { key: "]" });
    expect(within(row).getByText("Nov 5, 2026, forecast, 1 scheduled")).toBeInTheDocument();
    const payday = screen.getByTestId("chart-day-card");
    expect(within(payday).getByText("+$400.00")).toBeInTheDocument();
    // The description equals the payee here: one line.
    expect(within(payday).getAllByText("Example Employer")).toHaveLength(1);
    // Enter keeps that card open.
    fireEvent.keyDown(img, { key: "Enter" });
    expect(screen.getByTestId("chart-day-card")).toHaveAttribute("data-pinned", "true");
    fireEvent.keyDown(img, { key: "Escape" });
    expect(screen.getByTestId("chart-day-card")).not.toHaveAttribute("data-pinned");
  });
});

describe("BalanceCard default window scheduled days (#1442, #1569)", () => {
  it("marks every scheduled day once, with a tick under the plot, on 3 months back and 30 days ahead", async () => {
    const chart = balanceChartOut({
      history: [["2026-08-03", "300.0000"], ["2026-09-15", "260.0000"], ["2026-11-03", "200.0000"]],
      forecast: [
        { date: "2026-11-03", value: "200.0000" },
        { date: "2026-11-10", value: "150.0000", events: [chartEvent("Phone", "-50.0000")] },
        { date: "2026-11-20", value: "90.0000", events: [chartEvent("Rent", "-60.0000")] },
        { date: "2026-12-01", value: "490.0000", events: [chartEvent("Payroll", "400.0000")] },
        { date: "2026-12-03", value: "470.0000", events: [chartEvent("Insurance", "-20.0000")] },
      ],
      lowest: 5,
    });
    mockApi({ [ROUTE]: ok(chart) });
    renderWithProviders(<Harness account={accountOut()} />);
    await screen.findByText("In 30 days");
    expect(screen.getAllByTestId("chart-scheduled-target")).toHaveLength(4);
    expect(screen.queryByTestId("chart-dot")).toBeNull();
    // On the line itself only today's dot (and its pulse) and the low's ring.
    expect(screen.getByRole("img").querySelectorAll("circle")).toHaveLength(3);
  });
});

describe("BalanceCard summary tiles (#1260, #1333)", () => {
  it("shows the read's three figures and one marked low", async () => {
    mockApi({ [ROUTE]: ok(balanceChartOut()) });
    renderWithProviders(<Harness account={accountOut()} />);

    const tiles = await screen.findByTestId("balance-summary-tiles");
    expect(tiles.children).toHaveLength(3);
    expect(tiles.children[0]).toHaveTextContent("Change, past 3 months");
    expect(tiles.children[0]).toHaveTextContent("+100% · the forecast is not counted");
    expect(tiles.children[1]).toHaveTextContent("Lowest$80.00Nov 4, 2026 · forecast");
    expect(tiles.children[2]).toHaveTextContent("In 30 days$480.00Nov 5, 2026 · forecast");
    expect(screen.getAllByTestId("chart-mark-label")).toHaveLength(1);
    expect(screen.getByTestId("chart-header")).toHaveClass("h-7", "whitespace-nowrap", "overflow-hidden");
  });

  it("shows the amount alone when the server leaves the percent out", async () => {
    mockApi({ [ROUTE]: ok(balanceChartOut({ over: { tiles: { ...balanceChartOut().tiles, change_pct: null } } })) });
    renderWithProviders(<Harness account={accountOut()} />);
    const tiles = await screen.findByTestId("balance-summary-tiles");
    expect(tiles.children[0]).toHaveTextContent(/today\. The forecast is not counted\.the forecast is not counted$/);
    expect(tiles.children[0]).not.toHaveTextContent("%");
  });

  it.each([
    ["1m", "past month"], ["3m", "past 3 months"], ["6m", "past 6 months"],
    ["ytd", "this year"], ["1y", "past year"], ["5y", "past 5 years"],
    ["10y", "past 10 years"], ["all", "all time"],
  ] as const)("names the %s history window and shows two figures with the forecast off", async (range, phrase) => {
    mockApi({ [ROUTE]: (init) => answer(init) });
    renderWithProviders(<Harness account={accountOut()} initial={{ history: range, forecast: "off" }} />);
    expect(await screen.findByText(`Change, ${phrase}`)).toBeInTheDocument();
    expect(screen.getByTestId("balance-summary-tiles").children).toHaveLength(2);
    expect(screen.getByRole("img", { name: new RegExp(`^Balance ${phrase}:`) })).toBeInTheDocument();
  });

  it("offers only the windows the history covers and names the answered window (#1208)", async () => {
    mockApi({
      [ROUTE]: ok(balanceChartOut({ forecast: null, over: { history: "all", ranges: ["1m", "3m", "all"] } })),
    });
    renderWithProviders(<Harness account={accountOut()} initial={{ history: "1y", forecast: "off" }} />);
    await screen.findByText("Change, all time");
    const group = screen.getByRole("group", { name: "History" });
    expect(within(group).getAllByRole("button").map((b) => b.textContent)).toEqual(["1M", "3M", "All"]);
    expect(within(group).getByRole("button", { name: "All" })).toHaveAttribute("aria-pressed", "true");
  });

  it("shows no history switch when one window is available", async () => {
    mockApi({ [ROUTE]: ok(balanceChartOut({ forecast: null, over: { history: "all", ranges: ["all"] } })) });
    renderWithProviders(<Harness account={accountOut()} initial={{ history: "3m", forecast: "off" }} />);
    await screen.findByText("Change, all time");
    expect(screen.queryByRole("group", { name: "History" })).not.toBeInTheDocument();
  });

  it.each(["90", "365"] as const)("names the %s-day ending", async (ahead) => {
    mockApi({ [ROUTE]: (init) => answer(init) });
    renderWithProviders(<Harness account={accountOut()} initial={{ history: "3m", forecast: ahead }} />);
    expect(await screen.findByText(`In ${ahead} days`)).toBeInTheDocument();
  });

  it("warns on the lowest tile with the server's distance below the minimum, and says the first day", async () => {
    const base = balanceChartOut();
    const chart = balanceChartOut({
      over: {
        markers: [...base.markers, { kind: "minimum_balance", value: "100.0000" }],
        alerts: [{ kind: "below_minimum", date: "2026-11-04", value: "80.0000", threshold: "100.0000", opening: false }],
        tiles: { ...base.tiles, lowest: { ...base.tiles.lowest!, below_minimum: "20.0000" } },
      },
    });
    mockApi({ [ROUTE]: ok(chart) });
    renderWithProviders(<Harness account={accountOut({ min_balance: "100.0000" })} />);
    const detail = await screen.findByText("Nov 4, 2026 · $20.00 below your $100 minimum");
    expect(detail.parentElement).toHaveClass("text-destructive");
    expect(screen.getByTestId("chart-floor")).toHaveTextContent("Minimum $100");
    expect(screen.getByTestId("balance-alerts")).toHaveTextContent("Falls below your $100 minimum on Nov 4, 2026.");
  });

  it("says an alert the opening balance already makes as now", async () => {
    mockApi({
      [ROUTE]: ok(
        balanceChartOut({
          over: {
            alerts: [{ kind: "below_zero", date: "2026-11-03", value: "-50.0000", threshold: "0", opening: true }],
          },
        }),
      ),
    });
    renderWithProviders(<Harness account={accountOut()} />);
    expect(await screen.findByTestId("balance-alerts")).toHaveTextContent("Is below zero now.");
  });

  it("shows no end figure when the server sends none", async () => {
    const base = balanceChartOut();
    mockApi({ [ROUTE]: ok(balanceChartOut({ over: { tiles: { ...base.tiles, at_end: null } } })) });
    renderWithProviders(<Harness account={accountOut()} />);
    expect((await screen.findByTestId("balance-summary-tiles")).children).toHaveLength(2);
  });

  it("shows the figures behind the change in a card a keyboard reaches, and says them to a screen reader", async () => {
    mockApi({ [ROUTE]: ok(balanceChartOut()) });
    renderWithProviders(<Harness account={accountOut()} />);
    const chip = await screen.findByTestId("balance-change");
    expect(chip).toHaveAttribute("tabindex", "0");
    expect(spokenText(chip)).toBe(
      "Change +$100.00 (+100%), from $100.00 on Nov 1, 2026 to $200.00 today. The forecast is not counted.",
    );
    const card = await focusTip(chip);
    expect(within(card).getByTestId("change-card")).toHaveTextContent(
      "Past 3 monthsNov 1, 2026$100.00Today$200.00Change+$100.00 (+100%)The forecast is not counted.",
    );
  });
});

describe("BalanceCard summary row on hover (#1143)", () => {
  it("puts the hovered day there instead: a day ahead says it is a forecast and what is scheduled", async () => {
    mockApi({ [ROUTE]: ok(balanceChartOut()) });
    renderWithProviders(<Harness account={accountOut()} />);

    const chart = await screen.findByRole("img");
    chart.focus();
    fireEvent.keyDown(chart, { key: "End" });
    fireEvent.keyDown(chart, { key: "ArrowLeft" });
    const row = screen.getByTestId("chart-header");
    expect(within(row).getByText("Nov 4, 2026, forecast, 2 scheduled")).toBeInTheDocument();
    const dayCard = screen.getByTestId("chart-day-card");
    expect(within(dayCard).getByText("Rent")).toBeInTheDocument();
    expect(within(dayCard).getByText("Phone")).toBeInTheDocument();

    fireEvent.keyDown(chart, { key: "Home" });
    expect(within(row).getByText("Nov 1, 2026")).toBeInTheDocument();
    expect(within(row).getByText("$100.00")).toBeInTheDocument();
    expect(screen.getByTestId("chart-day-card")).toHaveClass("hidden");
  });
});

describe("BalanceCard on a liability (#594, #1144)", () => {
  /** A card's read: every value already what is owed. */
  const owedChart = () => {
    const chart = balanceChartOut({
      history: [["2026-11-01", "300.0000"], ["2026-11-03", "320.0000"]],
      forecast: [
        { date: "2026-11-03", value: "320.0000" },
        { date: "2026-11-04", value: "410.0000", events: [chartEvent("Store", "-90.0000")] },
        { date: "2026-11-05", value: "10.0000", events: [chartEvent("Payment", "400.0000")] },
      ],
      lowest: 3,
      over: { owed: true },
    });
    chart.tiles = { ...chart.tiles, change: "20.0000", change_pct: "6.67" };
    return chart;
  };

  it("charts what a card owes on both sides of Today", async () => {
    mockApi({ [ROUTE]: ok(owedChart()) });
    renderWithProviders(<Harness account={accountOut({ type: "credit_card", path: "liabilities.card" })} />);

    await screen.findByText("In 30 days");
    expect(screen.getByTestId("balance-change").parentElement).toHaveClass("text-destructive");
    expect(spokenText(screen.getByTestId("balance-change"))).toBe(
      "Change +$20.00 (+6.67%), from $300.00 on Nov 1, 2026 to $320.00 today. The forecast is not counted.",
    );
    expect(screen.getByRole("heading", { name: "Amount owed" })).toBeInTheDocument();
    expect(screen.getByText("Most owed")).toBeInTheDocument();
    expect(screen.getByText("$410.00")).toBeInTheDocument();
    expect(screen.queryByTestId("chart-floor")).not.toBeInTheDocument();
    expect(screen.queryByTestId("chart-limit")).not.toBeInTheDocument();
    const chart = screen.getByRole("img");
    expect(chart).toHaveAccessibleName(/Most owed \$410\.00 on Nov 4, 2026/);
    expect(chart).not.toHaveAccessibleName(/minimum|limit/);
  });

  it("draws the card limit and the server's distance over it", async () => {
    const chart = owedChart();
    chart.credit_limit = "400.0000";
    chart.alerts = [{ kind: "over_limit", date: "2026-11-04", value: "410.0000", threshold: null, opening: false }];
    chart.tiles = { ...chart.tiles, lowest: { ...chart.tiles.lowest!, over_limit: "10.0000" } };
    mockApi({ [ROUTE]: ok(chart) });
    renderWithProviders(<Harness account={accountOut({ type: "credit_card", credit_limit: "400.0000" })} />);
    expect(await screen.findByText("Nov 4, 2026 · $10.00 over your $400 limit")).toHaveClass("text-xs");
    expect(screen.getByTestId("chart-limit")).toHaveTextContent("Limit $400");
    expect(screen.queryByTestId("chart-floor")).toBeNull();
    expect(screen.queryByTestId("chart-shortfall")).toBeNull();
    expect(screen.getByTestId("chart-mark-label")).toHaveTextContent("Most owed $410.00");
    expect(screen.getByTestId("balance-alerts")).toHaveTextContent("Goes over your $400 limit on Nov 4, 2026.");
  });

  it("charts a loan as the amount owed: paid down is good news", async () => {
    const chart = balanceChartOut({
      history: [["2026-11-01", "300000.0000"], ["2026-11-03", "299000.0000"]],
      forecast: null,
      over: { owed: true, history: "1y" },
    });
    chart.tiles = { ...chart.tiles, change: "-1000.0000", change_pct: "-0.33" };
    mockApi({ [ROUTE]: ok(chart) });
    renderWithProviders(<Harness account={accountOut({ type: "loan", path: "liabilities.mortgage" })} initial={{ history: "1y", forecast: "off" }} />);

    await screen.findByText("Change, past year");
    expect(screen.getByTestId("balance-summary-tiles")).toHaveTextContent("-0.33% · the forecast is not counted");
    expect(screen.getByTestId("balance-change").parentElement).toHaveClass("text-success");
    expect(screen.getByRole("img").getAttribute("aria-label")).toContain("$300,000.00 on Nov 1, 2026 to $299,000.00");
    expect(chartCalls()).toEqual([["1y", null]]);
  });
});

describe("BalanceCard legend and details (#1144, #1490)", () => {
  it("keys the lines in a legend that explains itself, and lists no events under the chart (#1901)", async () => {
    const chart = balanceChartOut({
      forecast: [
        { date: "2026-11-03", value: "200.0000" },
        { date: "2026-11-04", value: "80.0000", events: [chartEvent("Rent", "-100.0000"), chartEvent("Phone", "-20.0000")] },
        { date: "2026-11-05", value: "480.0000", events: [chartEvent("Payroll", "400.0000")] },
      ],
    });
    chart.footnote = { ...chart.footnote!, matches_pending: 1, suggestions_open: 1 };
    mockApi({ [ROUTE]: ok(chart) });
    renderWithProviders(<Harness account={accountOut()} onDatesChange={() => {}} />);

    const legend = await screen.findByRole("group", { name: "Chart legend" });
    // Only the keys, never a paragraph (#1490).
    expect(shownText(legend)).toBe("BalanceForecast · 2 scheduled");
    expect(screen.queryByText(/Dashed:|Shaded:|Select a day/)).toBeNull();
    expect(screen.queryByText(/suggestion/)).toBeNull();
    // Each key explains itself on keyboard focus (and hover).
    const forecast = within(legend).getByText("Forecast · 2 scheduled").closest<HTMLElement>("[tabindex]")!;
    expect((await focusTip(forecast)).textContent).toBe("What your 2 scheduled transactions do to the balance.");
    // A match waiting to be confirmed is not the chart's to say (#1569).
    expect(within(legend).queryByRole("link")).toBeNull();
    expect(screen.queryByText(/to confirm/)).toBeNull();
    // Selecting a day: the chart says so to a screen reader, the day card on hover.
    const img = screen.getByRole("img", { name: /Select a day to see it in the register\./ });
    img.focus();
    fireEvent.keyDown(img, { key: "End" });
    fireEvent.keyDown(img, { key: "ArrowLeft" });
    expect(screen.getByTestId("chart-day-card")).toHaveTextContent("Click to see it in the register");
    expect(screen.queryByText(/Upcoming and estimate details/)).toBeNull();
    expect(screen.getByRole("region", { name: "Balance" }).querySelector("details")).toBeNull();
    expect(screen.queryByTestId("balance-alerts")).toBeNull();
  });

  it("keys a flat forecast as No scheduled transactions, with no match", async () => {
    const chart = balanceChartOut({
      forecast: [{ date: "2026-11-03", value: "200.0000" }, { date: "2026-11-04", value: "200.0000" }],
      lowest: 0,
    });
    chart.footnote = { ...chart.footnote!, scheduled_count: 0, flat: true };
    mockApi({ [ROUTE]: ok(chart) });
    renderWithProviders(<Harness account={accountOut()} />);
    const legend = await screen.findByRole("group", { name: "Chart legend" });
    expect(shownText(legend)).toBe("BalanceNo scheduled transactions");
    const flat = within(legend).getByText("No scheduled transactions").closest<HTMLElement>("[tabindex]")!;
    expect((await focusTip(flat)).textContent).toBe("Nothing is scheduled on this account, so the forecast stays flat.");
    expect(screen.queryByRole("img", { name: /Select a day/ })).toBeNull();
  });

  it("keys what is owed on a card", async () => {
    const chart = balanceChartOut({
      forecast: [{ date: "2026-11-03", value: "200.0000" }, { date: "2026-11-04", value: "180.0000", events: [chartEvent("Gym", "20.0000")] }],
      lowest: 0,
    });
    chart.owed = true;
    chart.footnote = { ...chart.footnote!, scheduled_count: 1, flat: false };
    mockApi({ [ROUTE]: ok(chart) });
    renderWithProviders(<Harness account={accountOut({ type: "credit_card" })} />);
    const legend = await screen.findByRole("group", { name: "Chart legend" });
    expect(shownText(legend)).toBe("Amount owedForecast · 1 scheduled");
    const forecast = within(legend).getByText("Forecast · 1 scheduled").closest<HTMLElement>("[tabindex]")!;
    expect((await focusTip(forecast)).textContent).toBe("What your 1 scheduled transaction does to the amount owed.");
  });
});

describe("BalanceCard schedules that end (#1903)", () => {
  const ending = (...names: string[]) =>
    names.map((name, i) => ({ schedule_id: `s-${i}`, name, last_date: `2026-11-${10 + i}` }));
  const show = async (over: Partial<ChartOut>) => {
    mockApi({ [ROUTE]: ok(balanceChartOut({ over })) });
    renderWithProviders(<Harness account={accountOut()} />);
    await screen.findByTestId("balance-legend");
  };

  it.each([
    [["Payroll"], "Ends in this period: Payroll, Nov 10, 2026"],
    [["Payroll", "Gym", "Water"], "Ends in this period: Payroll, Nov 10, 2026 · Gym, Nov 11, 2026 · Water, Nov 12, 2026"],
    [
      ["Payroll", "Gym", "Water", "Phone", "Rent"],
      "Ends in this period: Payroll, Nov 10, 2026 · Gym, Nov 11, 2026 · Water, Nov 12, 2026 and 2 more",
    ],
  ])("names up to three of %j in one line", async (names, line) => {
    await show({ schedules_ending: ending(...names) });
    expect(screen.getByTestId("balance-ending").textContent).toBe(line);
  });

  it("says nothing when none ends", async () => {
    await show({ schedules_ending: [] });
    expect(screen.queryByTestId("balance-ending")).toBeNull();
  });
});

describe("BalanceCard choosing days", () => {
  it("hands over a past day, today, and a day ahead", async () => {
    mockApi({ [ROUTE]: ok(balanceChartOut()) });
    const onDatesChange = vi.fn();
    renderWithProviders(<Harness account={accountOut()} onDatesChange={onDatesChange} />);

    const chart = await screen.findByRole("img");
    chart.focus();
    fireEvent.keyDown(chart, { key: "Home" });
    fireEvent.keyDown(chart, { key: "Enter" });
    expect(onDatesChange).toHaveBeenLastCalledWith({ start: "2026-11-01", end: "2026-11-01" });
    fireEvent.keyDown(chart, { key: "ArrowRight" });
    fireEvent.keyDown(chart, { key: "ArrowRight" });
    fireEvent.keyDown(chart, { key: "Enter" });
    expect(onDatesChange).toHaveBeenLastCalledWith({ start: "2026-11-03", end: "2026-11-03" });
    fireEvent.keyDown(chart, { key: "End" });
    fireEvent.keyDown(chart, { key: "Enter" });
    expect(onDatesChange).toHaveBeenLastCalledWith({ start: "2026-11-05", end: "2026-11-05" });
    fireEvent.keyDown(chart, { key: "Escape" });
    expect(screen.queryByTestId("chart-crosshair")).not.toBeInTheDocument();
  });
});

describe("BalanceCard basics (#594)", () => {
  it("names brokerage's cash-and-holdings basis", async () => {
    mockApi({ [ROUTE]: ok(balanceChartOut({ forecast: null, over: { method: "postings+holdings" } })) });
    renderWithProviders(<Harness account={accountOut({ type: "brokerage" })} />);
    expect(await screen.findByText(/Cash and holdings/)).toBeInTheDocument();
  });

  it("says so when there is no history, and reports a failed load", async () => {
    mockApi({
      [ROUTE]: ok(balanceChartOut({ history: [["2026-11-03", "0"]], forecast: null, over: { first_activity: null } })),
    });
    const { unmount } = renderWithProviders(<Harness account={accountOut({ type: "brokerage" })} />);
    expect(await screen.findByText("No balance history yet.")).toBeInTheDocument();
    unmount();

    mockApi({ [ROUTE]: fail(500, "database unavailable") });
    renderWithProviders(<Harness account={accountOut({ type: "brokerage" })} />);
    expect(await screen.findByText("Could not load the balance chart: database unavailable")).toBeInTheDocument();
  });

  it("draws the history alone, with the error, when the read with the forecast fails", async () => {
    mockApi({
      [ROUTE]: (init) =>
        init.params?.query?.forecast != null ? fail(500, "forecast unavailable") : answer(init),
    });
    renderWithProviders(<Harness account={accountOut()} />);
    expect(await screen.findByText("Could not load the forecast: forecast unavailable")).toBeInTheDocument();
    expect(await screen.findByRole("img")).toBeInTheDocument();
    expect(screen.getByTestId("chart-line")).toBeInTheDocument();
    expect(screen.queryByTestId("chart-projected")).toBeNull();
    expect(chartCalls()).toEqual([["3m", 30], ["3m", null]]);
  });

  it("keeps the chart on screen, with the error, when a range switch fails", async () => {
    mockApi({
      [ROUTE]: (init) => (init.params?.query?.history === "6m" ? fail(500, "database unavailable") : answer(init)),
    });
    renderWithProviders(<Harness account={accountOut()} />);
    const before = await screen.findByRole("img");
    await userEvent.click(screen.getByRole("button", { name: "6M" }));
    expect(await screen.findByText("Could not load the balance chart: database unavailable")).toBeInTheDocument();
    expect(screen.getByRole("img")).toBe(before);
  });

  it("trims a percent's trailing zeros", () => {
    expect(trimZeros("12.50")).toBe("12.5");
    expect(trimZeros("10.00")).toBe("10");
    expect(trimZeros("0.00")).toBe("0");
  });
});

describe("BalanceCard drawing (#1143, #1144)", () => {
  it("draws the history solid to a Today divider and the forecast dashed after it, and the low mark", async () => {
    mockApi({ [ROUTE]: ok(balanceChartOut()) });
    renderWithProviders(<Harness account={accountOut()} />);
    await screen.findByText("In 30 days");
    expect(screen.getByTestId("chart-today")).toHaveTextContent("Today");
    expect(screen.getByTestId("chart-projected")).toHaveAttribute("stroke-dasharray", "5 5");
    expect(screen.getByTestId("chart-projected").getAttribute("d")).toMatch(/^M[\d.]+,[\d.]+(H[\d.]+(V[\d.]+)?)+$/);
    expect(screen.getByTestId("chart-mark-label")).toHaveTextContent("Lowest $80.00 · Nov 4");
    expect(screen.getByTestId("chart-area")).toBeInTheDocument();
    // The plot keeps its 210 px; the row of scheduled days adds 16 under
    // the axis, one target per scheduled day, the low's included (#1442).
    expect(screen.getByRole("img")).toHaveAttribute("height", "226");
    expect(screen.getAllByTestId("chart-scheduled-target")).toHaveLength(2);
  });

  it("draws no divider and no dashed part with the forecast off", async () => {
    mockApi({ [ROUTE]: ok(balanceChartOut({ forecast: null, over: { history: "1y" } })) });
    renderWithProviders(<Harness account={accountOut({ type: "brokerage" })} />);
    await screen.findByText("Change, past year");
    expect(screen.queryByTestId("chart-today")).toBeNull();
    expect(screen.queryByTestId("chart-projected")).toBeNull();
  });

  it("draws one line for an estimate and marks its amount ≈ on the day's card (#1901)", async () => {
    const rent = chartEvent("Rent", "-100.0000", {
      basis: "rolling_avg_3",
      certainty: {
        status: "estimated",
        amount_estimated: true,
        amount_source: "Average of the last 3 payments",
        date_estimated: false,
        amount: { state: "estimated", value: "-100", source: "history", as_of: "2026-11-01" },
        date: { state: "confirmed", value: "2026-11-04", source: "rule", as_of: "2026-11-01" },
      } as EventOut["certainty"],
    });
    // A server from before the range went still sends one: it is not drawn.
    const chart = balanceChartOut({
      forecast: [
        { date: "2026-11-03", value: "200.0000", low: "200.0000", high: "200.0000" },
        { date: "2026-11-04", value: "80.0000", low: "-20.0000", high: "110.0000", events: [rent, chartEvent("Phone", "-20.0000")] },
        { date: "2026-11-05", value: "480.0000", low: "380.0000", high: "510.0000", events: [chartEvent("Payroll", "400.0000")] },
      ],
    });
    chart.footnote = { ...chart.footnote!, banded: true, could_dip: { date: "2026-11-04", value: "-20.0000" } };
    mockApi({ [ROUTE]: ok(chart) });
    renderWithProviders(<Harness account={accountOut()} />);
    const img = await screen.findByRole("img");
    expect(screen.queryByText(/Could dip|Could be|Estimate range/)).toBeNull();
    expect(img.querySelector('[fill="var(--chart-band)"]')).toBeNull();
    img.focus();
    fireEvent.keyDown(img, { key: "End" });
    fireEvent.keyDown(img, { key: "ArrowLeft" });
    const dayCard = screen.getByTestId("chart-day-card");
    expect(dayCard).toHaveTextContent("≈ −$100.00");
    expect(dayCard).toHaveTextContent("Average of the last 3 payments");
    expect(dayCard).toHaveTextContent("Balance after$80.00");
    expect(dayCard).not.toHaveTextContent("Could be");
    expect(screen.getByRole("region", { name: "Balance" })).not.toHaveTextContent("Could be");
  });

  it("shows income in the success colour in the day card", async () => {
    mockApi({ [ROUTE]: ok(balanceChartOut()) });
    renderWithProviders(<Harness account={accountOut()} />);
    const chart = await screen.findByRole("img");
    chart.focus();
    fireEvent.keyDown(chart, { key: "End" });
    expect(within(screen.getByTestId("chart-day-card")).getByText("+$400.00")).toHaveClass("text-success");
  });

  it("shades the forecast's days below the minimum, and colours the low's label", async () => {
    const base = balanceChartOut();
    mockApi({
      [ROUTE]: ok(
        balanceChartOut({
          over: {
            markers: [...base.markers, { kind: "minimum_balance", value: "100.0000" }],
            tiles: { ...base.tiles, lowest: { ...base.tiles.lowest!, below_minimum: "20.0000" } },
          },
        }),
      ),
    });
    renderWithProviders(<Harness account={accountOut({ min_balance: "100.0000" })} />);
    await screen.findByText(/below your .* minimum/);
    expect(screen.getByTestId("chart-shortfall")).toHaveAttribute("fill", "var(--color-destructive)");
    expect(screen.getByTestId("chart-mark-label")).toHaveAttribute("fill", "var(--color-destructive)");
  });
});

describe("BalanceCard draws once (#1152)", () => {
  /** A reply the test hands over when it chooses. */
  function deferred<T>() {
    let resolve!: (value: T) => void;
    const promise = new Promise<T>((r) => (resolve = r));
    return { promise, resolve };
  }
  const ninety = () =>
    balanceChartOut({
      forecast: [
        { date: "2026-11-03", value: "200.0000" },
        { date: "2026-11-04", value: "80.0000" },
        { date: "2026-11-05", value: "480.0000" },
        { date: "2026-11-06", value: "430.0000" },
      ],
      lowest: 4,
      over: { forecast: 90 },
    });

  it("shows the loading placeholder until the read is in", async () => {
    const pending = deferred<ReturnType<typeof ok>>();
    mockApi({ [ROUTE]: () => pending.promise });
    const { container } = renderWithProviders(<Harness account={accountOut()} />);
    await waitFor(() => expect(chartCalls()).toEqual([["3m", 30]]));
    await new Promise((r) => setTimeout(r, 20));
    expect(screen.queryByRole("img")).toBeNull();
    expect(container.querySelector(".animate-pulse")).not.toBeNull();

    pending.resolve(ok(balanceChartOut()));
    await screen.findByRole("img");
    expect(screen.getByTestId("chart-today")).toBeInTheDocument();
    expect(screen.getByTestId("chart-projected")).toBeInTheDocument();
    expect(container.querySelector(".animate-pulse")).toBeNull();
  });

  it("keeps the last chart while bank matching is in progress and retries", async () => {
    let settled = false;
    mockApi({
      [ROUTE]: (init) => (init.params?.query?.forecast !== 90 || settled
        ? ok(init.params?.query?.forecast === 90 ? ninety() : balanceChartOut())
        : fail(503, { code: "forecast_updating", message: "The forecast is updating." })),
    });
    renderWithProviders(<Harness account={accountOut()} />);
    const previous = await screen.findByRole("img");
    await userEvent.click(screen.getByRole("button", { name: "90d" }));
    await waitFor(() => expect(chartCalls()).toEqual([["3m", 30], ["3m", 90]]));
    expect(screen.getByRole("img")).toBe(previous);
    expect(previous).toHaveClass("opacity-50");
    settled = true;
    await waitFor(() => expect(screen.getByRole("img")).not.toBe(previous), { timeout: 3500 });
    expect(await screen.findByText("In 90 days")).toBeInTheDocument();
  });

  it("keeps the previous chart dimmed on a range switch, then draws the new one once", async () => {
    const later = deferred<ReturnType<typeof ok>>();
    mockApi({
      [ROUTE]: (init) => (init.params?.query?.forecast === 90 ? later.promise : ok(balanceChartOut())),
    });
    renderWithProviders(<Harness account={accountOut()} />);
    const before = await screen.findByRole("img");
    const thirtyDays = screen.getByTestId("chart-projected").getAttribute("d");

    await userEvent.click(screen.getByRole("button", { name: "90d" }));
    await waitFor(() => expect(chartCalls()).toEqual([["3m", 30], ["3m", 90]]));
    expect(screen.getByRole("img")).toBe(before);
    expect(before).toHaveClass("opacity-50");
    expect(screen.getByTestId("chart-projected").getAttribute("d")).toBe(thirtyDays);
    // The words still name the window on screen.
    expect(screen.getByText("In 30 days")).toBeInTheDocument();

    later.resolve(ok(ninety()));
    await waitFor(() => expect(screen.getByRole("img")).not.toBe(before));
    expect(screen.getByRole("img")).not.toHaveClass("opacity-50");
    expect(screen.getByTestId("chart-projected").getAttribute("d")).not.toBe(thirtyDays);
  });

  it("neither dims nor draws again on a background refetch of the same ranges", async () => {
    let reply = balanceChartOut();
    mockApi({ [ROUTE]: () => ok(reply) });
    const { queryClient } = renderWithProviders(<Harness account={accountOut()} />);
    const before = await screen.findByRole("img");
    const old = screen.getByTestId("chart-projected").getAttribute("d");

    const refetched = deferred<void>();
    reply = { ...ninety(), forecast: 30 };
    void queryClient.invalidateQueries({ queryKey: ["balance-chart"] }).then(() => refetched.resolve());
    expect(screen.getByRole("img")).not.toHaveClass("opacity-50");
    await refetched.promise;
    await waitFor(() => expect(screen.getByTestId("chart-projected").getAttribute("d")).not.toBe(old));
    expect(screen.getByRole("img")).toBe(before);
    expect(before).not.toHaveClass("opacity-50");
  });
});

describe("BalanceCard on a brokerage account (#1344)", () => {
  const invested = () => {
    const chart = balanceChartOut({
      history: [["2026-11-01", "1000.0000"], ["2026-11-02", "1600.0000"], ["2026-11-03", "1640.0000"]],
      forecast: null,
      over: { method: "postings+holdings" },
    });
    const putIn = ["1000.0000", "1500.0000", "1500.0000"];
    const gain = ["0.0000", "100.0000", "140.0000"];
    chart.points = chart.points.map((p, i) => ({ ...p, put_in: putIn[i], gain: gain[i] }));
    chart.tiles = { ...chart.tiles, gain: "140.0000" };
    return chart;
  };

  it("draws the starting value plus money added from the same read, the gap labelled with the server's gain", async () => {
    mockApi({ [ROUTE]: ok(invested()) });
    renderWithProviders(<Harness account={accountOut({ type: "brokerage" })} initial={{ history: "1y", forecast: "off" }} />);

    const img = await screen.findByRole("img");
    expect(screen.getByText("Starting value plus money added")).toBeInTheDocument();
    expect(within(screen.getByTestId("chart-gap")).getByText("+$140 gain")).toBeInTheDocument();
    expect(chartCalls()).toEqual([["1y", null]]);
    // The day card: the value, the dashed line's figure and the gain, all the server's.
    img.focus();
    fireEvent.keyDown(img, { key: "Home" });
    fireEvent.keyDown(img, { key: "ArrowRight" });
    const card = screen.getByTestId("chart-day-card");
    expect(card).not.toHaveClass("hidden");
    expect(card).toHaveTextContent("Starting value plus money added$1,500.00");
    expect(card).toHaveTextContent("Gain+$100.00");
  });

  it("leaves another account's card as it was", async () => {
    mockApi({ [ROUTE]: (init) => answer(init) });
    renderWithProviders(<Harness account={accountOut()} />);

    expect(await screen.findByText("In 30 days")).toBeInTheDocument();
    expect(screen.queryByText("Starting value plus money added")).not.toBeInTheDocument();
    expect(screen.queryByTestId("chart-gap")).not.toBeInTheDocument();
  });
});

describe("the remembered forecast (#1673)", () => {
  it("saves a picked forecast, and nothing when the history changes", async () => {
    mockApi({ [ROUTE]: (init) => answer(init) });
    const account = accountOut();
    const user = userEvent.setup();
    renderWithProviders(<Harness account={account} initial={{ history: "3m", forecast: "90" }} />);
    const pick = async (group: string, name: string) =>
      user.click(within(await screen.findByRole("group", { name: group })).getByRole("button", { name }));
    const reopened = () => readRanges(new URLSearchParams(), account).forecast;

    await pick("History", "1M");
    expect(reopened()).toBe("30");
    await pick("Forecast", "1Y");
    expect(reopened()).toBe("365");
    await pick("Forecast", "Off");
    expect(reopened()).toBe("off");
  });
});
