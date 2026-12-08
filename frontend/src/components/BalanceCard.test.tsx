import { useState } from "react";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import type { components } from "../api/schema";
import { chartDefaults, type ChartRanges } from "../lib/accountChart";
import { apiMock, fail, mockApi, ok } from "../test/api";
import { accountOut, balanceHistoryOut } from "../test/fixtures";
import { forecastOut } from "../test/overview";
import { shownText, spokenText } from "../test/a11y";
import { focusTip } from "../test/tooltip";
import { renderWithProviders } from "../test/render";
import { BalanceCard, trimZeros } from "./BalanceCard";

type AccountOut = components["schemas"]["AccountOut"];
type ForecastOut = components["schemas"]["ForecastOut"];
type EventOut = ForecastOut["days"][number]["events"][number];

const event = (label: string, amount: string, over: Partial<EventOut> = {}): EventOut => ({
  label,
  amount,
  overdue: false,
  projected: false,
  basis: null,
  certainty: null,
  range: null,
  transaction_id: null,
  ...over,
});

/** The card as the page holds it: ranges in state, from the type's defaults. */
function Harness({
  account,
  initial,
  onPickDate,
}: {
  account: AccountOut;
  initial?: ChartRanges;
  onPickDate?: (date: string, ahead: boolean) => void;
}) {
  const [ranges, setRanges] = useState<ChartRanges>(initial ?? chartDefaults(account));
  return <BalanceCard account={account} ranges={ranges} onRangesChange={setRanges} onPickDate={onPickDate} />;
}

const historyCalls = () =>
  apiMock.GET.mock.calls
    .filter(([path]) => path === "/accounts/{account_id}/balance/history")
    .map(([, init]) => (init as { params: { query: { range: string } } }).params.query.range);
const forecastCalls = () =>
  apiMock.GET.mock.calls
    .filter(([path]) => path === "/forecast")
    .map(([, init]) => (init as { params: { query: { days: number } } }).params.query.days);

/** History to Nov 3, then a forecast from Nov 3: a dip on Nov 4, payday Nov 5. */
const history = balanceHistoryOut({ range: "3m" });
const forecast = (over: Partial<ForecastOut> = {}) => {
  const f = forecastOut(
    "a-1",
    "200.0000",
    [
      ["2026-11-03", "200.0000"],
      ["2026-11-04", "80.0000"],
      ["2026-11-05", "480.0000"],
    ],
    { coverage: { instances: 3, matches_pending: 0, matches_pending_net: null, projected: 0, schedules_active: 2, suggestions_open: 0 }, ...over },
  );
  f.days[1].events = [event("Rent", "-100.0000"), event("Phone", "-20.0000")];
  f.days[2].events = [event("Payroll", "400.0000")];
  return f;
};


/** The shortfall chip, by its whole text (it is several spans). */
const chipText = (text: string) => (_: string, el: Element | null) =>
  el?.tagName === "SPAN" && el.className.includes("bg-destructive-soft") && el.textContent === text;

describe("BalanceCard ranges and defaults (#1144)", () => {
  it("opens a checking account at 3 months back and 30 days ahead", async () => {
    mockApi({
      "GET /accounts/{account_id}/balance/history": ok(history),
      "GET /forecast": ok(forecast()),
    });
    renderWithProviders(<Harness account={accountOut()} />);

    expect(await screen.findByText("Next 30 days:")).toBeInTheDocument();
    expect(historyCalls()).toEqual(["3m"]);
    expect(forecastCalls()).toEqual([30]);
    const historyGroup = screen.getByRole("group", { name: "History" });
    expect(within(historyGroup).getByRole("button", { name: "3M" })).toHaveAttribute("aria-pressed", "true");
    const forecastGroup = screen.getByRole("group", { name: "Forecast" });
    expect(within(forecastGroup).getByRole("button", { name: "30d" })).toHaveAttribute("aria-pressed", "true");
    expect(within(forecastGroup).getAllByRole("button").map((b) => b.textContent)).toEqual(["Off", "30d", "90d", "1Y"]);
  });

  it("opens a brokerage account at a year with the forecast off, and asks for what a chip names", async () => {
    mockApi({
      "GET /accounts/{account_id}/balance/history": (init) =>
        ok(balanceHistoryOut({ range: String(init.params?.query?.range) })),
      "GET /forecast": ok(forecast()),
    });
    renderWithProviders(<Harness account={accountOut({ type: "brokerage" })} />);

    expect(await screen.findByText("Past year")).toBeInTheDocument();
    expect(forecastCalls()).toEqual([]);
    expect(screen.queryByText(/^Next/)).not.toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "6M" }));
    expect(await screen.findByText("Past 6 months")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "90d" }));
    expect(await screen.findByText("Next 90 days:")).toBeInTheDocument();
    expect(historyCalls()).toEqual(["1y", "6m"]);
    expect(forecastCalls()).toEqual([90]);
  });

  it("offers no forecast on a closed account", async () => {
    mockApi({ "GET /accounts/{account_id}/balance/history": ok(history) });
    renderWithProviders(<Harness account={accountOut({ closed_at: "2026-11-02T00:00:00Z" })} />);

    expect(await screen.findByText("Past 3 months")).toBeInTheDocument();
    expect(screen.getByRole("group", { name: "History" })).toBeInTheDocument();
    expect(screen.queryByRole("group", { name: "Forecast" })).not.toBeInTheDocument();
    expect(forecastCalls()).toEqual([]);
  });
});

describe("BalanceCard join at Today (#1144)", () => {
  it("starts the forecast at the header's balance when the history's today differs", async () => {
    // A future-dated pending row: the live balance (start_balance) is 170,
    // the history's as-of-today 200.
    const f = forecastOut("a-1", "170.0000", [
      ["2026-11-03", "170.0000"],
      ["2026-11-04", "170.0000"],
    ]);
    mockApi({ "GET /accounts/{account_id}/balance/history": ok(history), "GET /forecast": ok(f) });
    renderWithProviders(<Harness account={accountOut()} />);

    const chart = await screen.findByRole("img", { name: /\$170\.00 today/ });
    // Nov 1, Nov 2, today (the join), today (day 0), Nov 4: read today's join point.
    chart.focus();
    fireEvent.keyDown(chart, { key: "Home" });
    fireEvent.keyDown(chart, { key: "ArrowRight" });
    fireEvent.keyDown(chart, { key: "ArrowRight" });
    const row = screen.getByTestId("chart-header");
    expect(within(row).getByText("$170.00")).toBeInTheDocument();
    expect(within(row).getByText("Nov 3, 2026")).toBeInTheDocument();
    expect(within(row).queryByText("$200.00")).not.toBeInTheDocument();
    // The solid history and the dashed forecast meet at that point.
    const solid = screen.getByTestId("chart-line").getAttribute("d")!;
    const dashed = screen.getByTestId("chart-projected").getAttribute("d")!;
    expect(dashed.startsWith(`M${solid.match(/([\d.]+,[\d.]+)$/)![1]}`)).toBe(true);
  });

  it("shows today's due and overdue events as day 0's step", async () => {
    const f = forecastOut("a-1", "200.0000", [
      ["2026-11-03", "140.0000"],
      ["2026-11-04", "140.0000"],
    ]);
    f.days[0].events = [event("Phone", "-60.0000", { overdue: true })];
    mockApi({ "GET /accounts/{account_id}/balance/history": ok(history), "GET /forecast": ok(f) });
    renderWithProviders(<Harness account={accountOut()} />);

    const chart = await screen.findByRole("img", { name: /\$200\.00 today/ });
    chart.focus();
    fireEvent.keyDown(chart, { key: "End" });
    fireEvent.keyDown(chart, { key: "ArrowLeft" });
    const row = screen.getByTestId("chart-header");
    expect(within(row).getByText("$140.00")).toBeInTheDocument();
    expect(within(row).getByText("Nov 3, 2026, forecast, 1 scheduled")).toBeInTheDocument();
    // Today's day card lists the overdue bill that makes the step.
    const dayCard = screen.getByTestId("chart-day-card");
    expect(dayCard).toHaveTextContent("Balance after$140.00");
    expect(within(dayCard).getByText("Phone")).toBeInTheDocument();
    expect(within(dayCard).getByText("overdue")).toBeInTheDocument();
    expect(within(dayCard).getByText("\u2212$60.00")).toBeInTheDocument();
  });
});

/** The summary row as the eye reads it: its parts in order, one space
 * apart; on a phone without what `max-sm:hidden` hides, nor what the row
 * drops as a narrow container (a container query wider than a phone's row). */
function rowText({ phone = false } = {}): string {
  const row = screen.getByTestId("chart-header");
  const hidden = (el: Element) =>
    phone && [...el.classList].some((c) => c === "max-sm:hidden" || c.startsWith("@max-"));
  const part = (el: Element): string =>
    hidden(el) || el.classList.contains("sr-only")
      ? ""
      : [...el.childNodes].map((n) => (n instanceof Element ? part(n) : (n.textContent ?? ""))).join("");
  return [...row.children]
    .map(part)
    .filter(Boolean)
    .join(" ")
    .replace(/\s+/g, " ")
    .trim();
}

describe("BalanceCard summary row (#1144, #1153)", () => {
  it("leads each half with its period: the change to today, then the lowest ahead", async () => {
    mockApi({ "GET /accounts/{account_id}/balance/history": ok(history), "GET /forecast": ok(forecast()) });
    renderWithProviders(<Harness account={accountOut()} />);

    await screen.findByText("Next 30 days:");
    expect(rowText()).toBe(
      "Past 3 months +$100.00 (+100%) · Next 30 days: lowest $80.00 on Nov 4, 2026, then $480.00 by Nov 5, 2026",
    );
    // On a phone: the forecast half alone, shortened, with its lead.
    expect(rowText({ phone: true })).toBe("Next 30 days: lowest $80.00 on Nov 4");
    expect(screen.getByTestId("change-chip").className).toContain("text-success");
    // Still one row that cannot wrap (decision 216).
    expect(screen.getByTestId("chart-header")).toHaveClass("h-7", "whitespace-nowrap", "overflow-hidden");
  });

  it.each([
    ["1m", "Past month"],
    ["3m", "Past 3 months"],
    ["6m", "Past 6 months"],
    ["ytd", "This year"],
    ["1y", "Past year"],
    ["5y", "Past 5 years"],
    ["10y", "Past 10 years"],
    ["all", "All time"],
  ] as const)("names the %s window %s, alone with the forecast off, on a phone too", async (range, phrase) => {
    mockApi({ "GET /accounts/{account_id}/balance/history": ok(balanceHistoryOut({ range })) });
    renderWithProviders(<Harness account={accountOut()} initial={{ history: range, forecast: "off" }} />);
    await screen.findByText(phrase);
    expect(rowText()).toBe(`${phrase} +$100.00 (+100%)`);
    expect(rowText({ phone: true })).toBe(`${phrase} +$100.00 (+100%)`);
    expect(screen.getByRole("img", { name: new RegExp(`^Balance ${phrase.toLowerCase()}:`) })).toBeInTheDocument();
  });

  it("offers only the windows the account's history covers, and names a window it answered as all (#1208)", async () => {
    mockApi({
      "GET /accounts/{account_id}/balance/history": ok(balanceHistoryOut({ range: "all", ranges: ["1m", "3m", "all"] })),
    });
    renderWithProviders(<Harness account={accountOut()} initial={{ history: "1y", forecast: "off" }} />);
    await screen.findByText("All time");
    const group = screen.getByRole("group", { name: "History" });
    expect(within(group).getAllByRole("button").map((b) => b.textContent)).toEqual(["1M", "3M", "All"]);
    expect(within(group).getByRole("button", { name: "All" })).toHaveAttribute("aria-pressed", "true");
  });

  it("shows no history switch when the account's history covers one window", async () => {
    mockApi({ "GET /accounts/{account_id}/balance/history": ok(balanceHistoryOut({ range: "all", ranges: ["all"] })) });
    renderWithProviders(<Harness account={accountOut()} initial={{ history: "3m", forecast: "off" }} />);
    await screen.findByText("All time");
    expect(screen.queryByRole("group", { name: "History" })).not.toBeInTheDocument();
  });

  it.each([
    ["90", "Next 90 days:"],
    ["365", "Next year:"],
  ] as const)("names the %s-day forecast %s", async (ahead, lead) => {
    mockApi({ "GET /accounts/{account_id}/balance/history": ok(history), "GET /forecast": ok(forecast()) });
    renderWithProviders(<Harness account={accountOut()} initial={{ history: "3m", forecast: ahead }} />);
    await screen.findByText(lead);
    expect(rowText()).toBe(
      `Past 3 months +$100.00 (+100%) · ${lead} lowest $80.00 on Nov 4, 2026, then $480.00 by Nov 5, 2026`,
    );
  });

  it("says from which day the forecast is below the minimum, and the low", async () => {
    mockApi({
      "GET /accounts/{account_id}/balance/history": ok(history),
      "GET /forecast": ok(forecast({ min_balance: "100.0000", first_shortfall: "2026-11-04" })),
    });
    renderWithProviders(<Harness account={accountOut({ min_balance: "100.0000" })} initial={{ history: "3m", forecast: "90" }} />);

    const chip = await screen.findByText(chipText("Below your $100.00 minimum from Nov 4, 2026"));
    expect(chip.className).toContain("bg-destructive-soft");
    expect(chip.querySelector("svg")).not.toBeNull();
    expect(rowText()).toBe(
      "Past 3 months +$100.00 (+100%) · Next 90 days: Below your $100.00 minimum from Nov 4, 2026 lowest $80.00",
    );
    // On a phone the low goes: the chart labels it.
    expect(rowText({ phone: true })).toBe("Next 90 days: Below $100.00 from Nov 4");
    expect(screen.getByTestId("chart-floor")).toHaveTextContent("Minimum $100");
  });

  it("shows the figures behind the change in a card a keyboard reaches, and says them to a screen reader", async () => {
    mockApi({ "GET /accounts/{account_id}/balance/history": ok(history), "GET /forecast": ok(forecast()) });
    renderWithProviders(<Harness account={accountOut()} />);
    const chip = await screen.findByTestId("change-chip");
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
    mockApi({ "GET /accounts/{account_id}/balance/history": ok(history), "GET /forecast": ok(forecast()) });
    renderWithProviders(<Harness account={accountOut()} />);

    const chart = await screen.findByRole("img");
    chart.focus();
    fireEvent.keyDown(chart, { key: "End" });
    fireEvent.keyDown(chart, { key: "ArrowLeft" });
    const row = screen.getByTestId("chart-header");
    expect(within(row).getByText("Nov 4, 2026, forecast, 2 scheduled")).toBeInTheDocument();
    expect(within(row).queryByText("Past 3 months")).not.toBeInTheDocument();
    const dayCard = screen.getByTestId("chart-day-card");
    expect(within(dayCard).getByText("Rent")).toBeInTheDocument();
    expect(within(dayCard).getByText("Phone")).toBeInTheDocument();

    // A past day: its balance and date, no forecast words, no day card.
    fireEvent.keyDown(chart, { key: "Home" });
    expect(within(row).getByText("Nov 1, 2026")).toBeInTheDocument();
    expect(within(row).getByText("$100.00")).toBeInTheDocument();
    expect(screen.getByTestId("chart-day-card")).toHaveClass("hidden");
  });
});

describe("BalanceCard on a liability (#594, #1144)", () => {
  it("charts what a card owes on both sides of Today", async () => {
    const card = balanceHistoryOut({
      range: "3m",
      points: [
        { date: "2026-11-01", balance: "-300.0000" },
        { date: "2026-11-03", balance: "-320.0000" },
      ],
      current: "-320.0000",
      change: "-20.0000",
      change_pct: "-6.67",
      low: { date: "2026-11-03", balance: "-320.0000" },
      high: { date: "2026-11-01", balance: "-300.0000" },
    });
    const f = forecastOut(
      "a-1",
      "-320.0000",
      [
        ["2026-11-03", "-320.0000"],
        ["2026-11-04", "-410.0000"],
        ["2026-11-05", "-10.0000"],
      ],
      { min_balance: "-400.0000", first_shortfall: "2026-11-04" },
    );
    mockApi({ "GET /accounts/{account_id}/balance/history": ok(card), "GET /forecast": ok(f) });
    renderWithProviders(
      <Harness account={accountOut({ type: "credit_card", path: "liabilities.card", min_balance: "-400.0000" })} />,
    );

    // More owed is bad news: red.
    await screen.findByText("Next 30 days:");
    expect(screen.getByTestId("change-chip").className).toContain("text-destructive");
    expect(rowText()).toBe(
      "Past 3 months +$20.00 (+6.67%) · Next 30 days: Below your -$400.00 minimum from Nov 4, 2026 most owed $410.00",
    );
    // The change's figures are what is owed too, the server's.
    expect(spokenText(screen.getByTestId("change-chip"))).toBe(
      "Change +$20.00 (+6.67%), from $300.00 on Nov 1, 2026 to $320.00 today. The forecast is not counted.",
    );
    expect(screen.getByRole("heading", { name: "Amount owed" })).toBeInTheDocument();
    // The chip reports the shortfall in the header's words; the low is the most owed.
    expect(screen.getByText(chipText("Below your -$400.00 minimum from Nov 4, 2026"))).toBeInTheDocument();
    expect(screen.getByText("most owed")).toBeInTheDocument();
    expect(screen.getByText("$410.00")).toBeInTheDocument();
    // The minimum is drawn at its negated value: 400 owed.
    expect(screen.getByTestId("chart-floor")).toHaveTextContent("Minimum $400");
    expect(screen.getByRole("img").getAttribute("aria-label")).toContain("$320.00 today, forecast most owed $410.00 on Nov 4, 2026");
  });

  it("says most owed ahead when no shortfall", async () => {
    const f = forecastOut("a-1", "-320.0000", [
      ["2026-11-03", "-320.0000"],
      ["2026-11-04", "-350.0000"],
    ]);
    mockApi({ "GET /accounts/{account_id}/balance/history": ok(history), "GET /forecast": ok(f) });
    renderWithProviders(<Harness account={accountOut({ type: "credit_card" })} />);
    await screen.findByText("Next 30 days:");
    expect(rowText()).toBe(
      "Past 3 months -$100.00 (-100%) · Next 30 days: most owed $350.00 on Nov 4, 2026, then $350.00 by Nov 4, 2026",
    );
  });

  it("charts a loan as the amount owed: paid down is good news, no forecast by default", async () => {
    mockApi({
      "GET /accounts/{account_id}/balance/history": ok(
        balanceHistoryOut({
          method: "postings",
          points: [
            { date: "2026-11-01", balance: "-300000.0000" },
            { date: "2026-11-03", balance: "-299000.0000" },
          ],
          current: "-299000.0000",
          change: "1000.0000",
          change_pct: "0.33",
          low: { date: "2026-11-01", balance: "-300000.0000" },
          high: { date: "2026-11-03", balance: "-299000.0000" },
        }),
      ),
    });
    renderWithProviders(<Harness account={accountOut({ type: "loan", path: "liabilities.mortgage" })} />);

    await screen.findByText("Past year");
    expect(rowText()).toBe("Past year -$1,000.00 (-0.33%)");
    expect(screen.getByTestId("change-chip").className).toContain("text-success");
    expect(screen.getByRole("img").getAttribute("aria-label")).toContain("$300,000.00 on Nov 1, 2026 to $299,000.00");
    expect(forecastCalls()).toEqual([]);
  });
});

describe("BalanceCard caption and details (#1144)", () => {
  it("says what the dashed line and the shading are, and lists the upcoming events", async () => {
    const f = forecast({
      coverage: { instances: 3, matches_pending: 1, matches_pending_net: "-5.0000", projected: 1, schedules_active: 2, suggestions_open: 1 },
    });
    f.days[1].low = "60.0000";
    f.days[1].high = "90.0000";
    mockApi({ "GET /accounts/{account_id}/balance/history": ok(history), "GET /forecast": ok(f) });
    renderWithProviders(<Harness account={accountOut()} onPickDate={() => {}} />);

    const caption = await screen.findByText(/^Dashed: what 2 scheduled transactions will do to the balance\./);
    expect(caption).toHaveTextContent("Shaded: the range of the estimated amounts.");
    expect(caption).toHaveTextContent("1 awaiting match confirmation (left out as paid).");
    expect(caption).toHaveTextContent("Select a day to see it in the register.");
    expect(within(caption).getByRole("link", { name: "1 suggestion open" })).toHaveAttribute("href", "/needs-attention");
    const details = screen.getByText("Upcoming and estimate details").closest("details")!;
    expect(within(details).getByText(/Nov 4, 2026 · Rent ·/)).toBeInTheDocument();
    expect(within(details).getByText(/Nov 5, 2026 · Payroll ·/)).toBeInTheDocument();
  });

  it("says the forecast is flat when nothing is scheduled", async () => {
    mockApi({
      "GET /accounts/{account_id}/balance/history": ok(history),
      "GET /forecast": ok(forecastOut("a-1", "200.0000", [["2026-11-03", "200.0000"], ["2026-11-04", "200.0000"]])),
    });
    renderWithProviders(<Harness account={accountOut()} />);
    expect(
      await screen.findByText("No scheduled transactions on this account, so the forecast is flat."),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Shaded/)).not.toBeInTheDocument();
  });
});

describe("BalanceCard selecting a day", () => {
  it("hands over a past day, today, and a day ahead", async () => {
    mockApi({ "GET /accounts/{account_id}/balance/history": ok(history), "GET /forecast": ok(forecast()) });
    const onPickDate = vi.fn();
    renderWithProviders(<Harness account={accountOut()} onPickDate={onPickDate} />);

    const chart = await screen.findByRole("img");
    chart.focus();
    fireEvent.keyDown(chart, { key: "Home" });
    fireEvent.keyDown(chart, { key: "Enter" });
    expect(onPickDate).toHaveBeenLastCalledWith("2026-11-01", false);
    fireEvent.keyDown(chart, { key: "ArrowRight" });
    fireEvent.keyDown(chart, { key: "ArrowRight" });
    fireEvent.keyDown(chart, { key: "Enter" });
    expect(onPickDate).toHaveBeenLastCalledWith("2026-11-03", false);
    fireEvent.keyDown(chart, { key: "End" });
    fireEvent.keyDown(chart, { key: "Enter" });
    expect(onPickDate).toHaveBeenLastCalledWith("2026-11-05", true);
    fireEvent.keyDown(chart, { key: "Escape" });
    expect(screen.queryByTestId("chart-crosshair")).not.toBeInTheDocument();
  });
});

describe("BalanceCard basics (#594)", () => {
  it("names brokerage's cash-and-holdings basis", async () => {
    mockApi({
      "GET /accounts/{account_id}/balance/history": ok(balanceHistoryOut({ method: "postings+holdings" })),
    });
    renderWithProviders(<Harness account={accountOut({ type: "brokerage" })} />);
    expect(await screen.findByText(/Cash and holdings/)).toBeInTheDocument();
  });

  it("says so when there is no history, and reports a failed load", async () => {
    mockApi({
      "GET /accounts/{account_id}/balance/history": ok(
        balanceHistoryOut({ points: [{ date: "2026-11-03", balance: "0" }], first_activity: null, change_pct: null }),
      ),
    });
    const { unmount } = renderWithProviders(<Harness account={accountOut({ type: "brokerage" })} />);
    expect(await screen.findByText("No balance history yet.")).toBeInTheDocument();
    unmount();

    mockApi({ "GET /accounts/{account_id}/balance/history": fail(500, "database unavailable") });
    renderWithProviders(<Harness account={accountOut({ type: "brokerage" })} />);
    expect(await screen.findByText("Could not load the balance history: database unavailable")).toBeInTheDocument();
  });

  it("reports a failed forecast", async () => {
    mockApi({
      "GET /accounts/{account_id}/balance/history": ok(history),
      "GET /forecast": fail(500, "forecast unavailable"),
    });
    renderWithProviders(<Harness account={accountOut()} />);
    expect(await screen.findByText("Could not load the forecast: forecast unavailable")).toBeInTheDocument();
  });

  it("trims a percent's trailing zeros", () => {
    expect(trimZeros("12.50")).toBe("12.5");
    expect(trimZeros("10.00")).toBe("10");
    expect(trimZeros("0.00")).toBe("0");
  });
});

describe("BalanceCard drawing (#1143, #1144)", () => {
  it("draws the history solid to a Today divider and the forecast dashed after it, one dot per event day", async () => {
    mockApi({ "GET /accounts/{account_id}/balance/history": ok(history), "GET /forecast": ok(forecast()) });
    renderWithProviders(<Harness account={accountOut()} />);
    await screen.findByText("Next 30 days:");
    expect(screen.getByTestId("chart-today")).toHaveTextContent("Today");
    expect(screen.getByTestId("chart-projected")).toHaveAttribute("stroke-dasharray", "5 5");
    expect(screen.getByTestId("chart-projected").getAttribute("d")).toMatch(/^M[\d.]+,[\d.]+(H[\d.]+(V[\d.]+)?)+$/);
    expect(screen.getAllByTestId("chart-dot")).toHaveLength(2);
    // The low ahead is labelled on the chart.
    expect(screen.getByTestId("chart-mark-label")).toHaveTextContent("Low $80.00 · Nov 4");
    expect(screen.getByTestId("chart-area")).toBeInTheDocument();
    // 210 px at full width.
    expect(screen.getByRole("img")).toHaveAttribute("height", "210");
  });

  it("draws no divider and no dashed part with the forecast off", async () => {
    mockApi({ "GET /accounts/{account_id}/balance/history": ok(balanceHistoryOut()) });
    renderWithProviders(<Harness account={accountOut({ type: "brokerage" })} />);
    await screen.findByText("Past year");
    expect(screen.queryByTestId("chart-today")).toBeNull();
    expect(screen.queryByTestId("chart-projected")).toBeNull();
  });

  it("shades the estimate range on the forecast part only, in steps, and says how low it could go", async () => {
    const f = forecast({ pessimistic_low: { date: "2026-11-04", balance: "-20.0000" } });
    f.days[1].low = "-20.0000";
    f.days[1].high = "110.0000";
    f.days[2].low = "380.0000";
    f.days[2].high = "510.0000";
    f.days[0].low = "200.0000";
    f.days[0].high = "200.0000";
    f.days[1].events[0] = event("Rent", "-100.0000", {
      basis: "rolling_avg_3",
      range: { low: "-200.0000", high: "-70.0000" },
      certainty: {
        status: "estimated",
        amount_estimated: true,
        date_estimated: false,
        amount: { state: "estimated", value: "-100", source: "history", as_of: "2026-11-01" },
        date: { state: "confirmed", value: "2026-11-04", source: "rule", as_of: "2026-11-01" },
      } as EventOut["certainty"],
    });
    mockApi({ "GET /accounts/{account_id}/balance/history": ok(history), "GET /forecast": ok(f) });
    renderWithProviders(<Harness account={accountOut()} />);
    expect(await screen.findByText(/Could dip to -\$20\.00 on Nov 4, 2026/)).toBeInTheDocument();
    const band = screen.getByTestId("chart-band");
    expect(band).toHaveAttribute("fill", "var(--chart-band)");
    // It starts at Today, where the dashed line starts, and steps.
    const dashed = screen.getByTestId("chart-projected").getAttribute("d")!;
    const todayX = dashed.match(/^M([\d.]+),/)![1];
    expect(band.getAttribute("d")).toMatch(new RegExp(`^M${todayX.replace(".", "\\.")},`));
    expect(band.getAttribute("d")).toMatch(/^M[\d.,]+H/);
    // The day card: the range of the day's balance and where an estimate comes from.
    const chart = screen.getByRole("img");
    chart.focus();
    fireEvent.keyDown(chart, { key: "End" });
    fireEvent.keyDown(chart, { key: "ArrowLeft" });
    const dayCard = screen.getByTestId("chart-day-card");
    expect(dayCard).toHaveTextContent("Could be-$20.00 to $110.00");
    expect(dayCard).toHaveTextContent("3-payment average");
    expect(dayCard).toHaveTextContent("\u2248 \u2212$100.00");
    fireEvent.keyDown(chart, { key: "Escape" });
    // The details list marks the estimate, heard as "estimated" (#556).
    const listed = screen.getByText(/Nov 4, 2026 · Rent ·/, { selector: "span" });
    expect(shownText(listed)).toContain("Rent · \u2248 \u2212$100.00");
    expect(spokenText(listed)).toContain("Rent · estimated \u2212$100.00");
  });

  it("shows income in the success colour in the day card", async () => {
    mockApi({ "GET /accounts/{account_id}/balance/history": ok(history), "GET /forecast": ok(forecast()) });
    renderWithProviders(<Harness account={accountOut()} />);
    const chart = await screen.findByRole("img");
    chart.focus();
    fireEvent.keyDown(chart, { key: "End" });
    expect(within(screen.getByTestId("chart-day-card")).getByText("+$400.00")).toHaveClass("text-success");
  });

  it("shades the forecast's days below the minimum, and colours the low's label", async () => {
    mockApi({
      "GET /accounts/{account_id}/balance/history": ok(history),
      "GET /forecast": ok(forecast({ min_balance: "100.0000", first_shortfall: "2026-11-04" })),
    });
    renderWithProviders(<Harness account={accountOut({ min_balance: "100.0000" })} />);
    await screen.findByText(/minimum/);
    expect(screen.getByTestId("chart-shortfall")).toHaveAttribute("fill", "var(--color-destructive)");
    expect(screen.getByTestId("chart-mark-label")).toHaveAttribute("fill", "var(--color-destructive)");
  });

  it("draws a card's minimum at what is owed, with no shortfall shade", async () => {
    const f = forecastOut(
      "a-1",
      "-320.0000",
      [
        ["2026-11-03", "-320.0000"],
        ["2026-11-04", "-410.0000"],
        ["2026-11-05", "-10.0000"],
      ],
      { min_balance: "-400.0000", first_shortfall: "2026-11-04" },
    );
    mockApi({ "GET /accounts/{account_id}/balance/history": ok(history), "GET /forecast": ok(f) });
    renderWithProviders(<Harness account={accountOut({ type: "credit_card", min_balance: "-400.0000" })} />);
    await screen.findByText(/minimum/);
    expect(screen.getByTestId("chart-floor")).toHaveTextContent("Minimum $400");
    expect(screen.queryByTestId("chart-shortfall")).toBeNull();
    expect(screen.getByTestId("chart-mark-label")).toHaveTextContent("Most owed $410.00");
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
    forecastOut("a-1", "200.0000", [
      ["2026-11-03", "200.0000"],
      ["2026-11-04", "80.0000"],
      ["2026-11-05", "480.0000"],
      ["2026-11-06", "430.0000"],
    ]);

  it("shows the loading placeholder until the forecast is in too, then draws history and forecast at once", async () => {
    const pending = deferred<ReturnType<typeof ok>>();
    mockApi({ "GET /accounts/{account_id}/balance/history": ok(history), "GET /forecast": () => pending.promise });
    const { container } = renderWithProviders(<Harness account={accountOut()} />);
    await waitFor(() => expect(historyCalls()).toEqual(["3m"]));
    await waitFor(() => expect(forecastCalls()).toEqual([30]));
    // The history is in, the forecast is not: no chart yet, the placeholder.
    await new Promise((r) => setTimeout(r, 20));
    expect(screen.queryByRole("img")).toBeNull();
    expect(container.querySelector(".animate-pulse")).not.toBeNull();

    pending.resolve(ok(forecast()));
    await screen.findByRole("img");
    expect(screen.getByTestId("chart-today")).toBeInTheDocument();
    expect(screen.getByTestId("chart-projected")).toBeInTheDocument();
    expect(container.querySelector(".animate-pulse")).toBeNull();
  });

  it("draws the history alone, with the error, when the forecast fails", async () => {
    mockApi({
      "GET /accounts/{account_id}/balance/history": ok(history),
      "GET /forecast": fail(500, "forecast unavailable"),
    });
    renderWithProviders(<Harness account={accountOut()} />);
    expect(await screen.findByText("Could not load the forecast: forecast unavailable")).toBeInTheDocument();
    expect(await screen.findByRole("img")).toBeInTheDocument();
    expect(screen.getByTestId("chart-line")).toBeInTheDocument();
    expect(screen.queryByTestId("chart-projected")).toBeNull();
    expect(screen.queryByTestId("chart-today")).toBeNull();
  });

  it("keeps the previous chart dimmed on a forecast range switch, then draws the new one once", async () => {
    const later = deferred<ReturnType<typeof ok>>();
    mockApi({
      "GET /accounts/{account_id}/balance/history": ok(history),
      "GET /forecast": (init) => (init.params?.query?.days === 90 ? later.promise : ok(forecast())),
    });
    renderWithProviders(<Harness account={accountOut()} />);
    const before = await screen.findByRole("img");
    const thirtyDays = screen.getByTestId("chart-projected").getAttribute("d");

    await userEvent.click(screen.getByRole("button", { name: "90d" }));
    await waitFor(() => expect(forecastCalls()).toEqual([30, 90]));
    // The same chart (not drawn again), dimmed, still the 30 days.
    expect(screen.getByRole("img")).toBe(before);
    expect(before).toHaveClass("opacity-50");
    expect(screen.getByTestId("chart-projected").getAttribute("d")).toBe(thirtyDays);

    later.resolve(ok(ninety()));
    await waitFor(() => expect(screen.getByRole("img")).not.toBe(before));
    const after = screen.getByRole("img");
    expect(after).not.toHaveClass("opacity-50");
    expect(screen.getByTestId("chart-projected").getAttribute("d")).not.toBe(thirtyDays);
  });

  it("keeps the chart dimmed on a history range switch until the new history is in", async () => {
    const later = deferred<ReturnType<typeof ok>>();
    mockApi({
      "GET /accounts/{account_id}/balance/history": (init) =>
        init.params?.query?.range === "6m" ? later.promise : ok(history),
      "GET /forecast": ok(forecast()),
    });
    renderWithProviders(<Harness account={accountOut()} />);
    const before = await screen.findByRole("img");
    await userEvent.click(screen.getByRole("button", { name: "6M" }));
    await waitFor(() => expect(historyCalls()).toEqual(["3m", "6m"]));
    expect(screen.getByRole("img")).toBe(before);
    expect(before).toHaveClass("opacity-50");
    // The words still name the window on screen.
    expect(screen.getByText("Past 3 months")).toBeInTheDocument();

    later.resolve(ok(balanceHistoryOut({ range: "6m" })));
    await waitFor(() => expect(screen.getByRole("img")).not.toBe(before));
    expect(screen.getByRole("img")).not.toHaveClass("opacity-50");
    expect(screen.getByText("Past 6 months")).toBeInTheDocument();
  });

  it("neither dims nor draws again on a background refetch of the same ranges", async () => {
    let reply = forecast();
    mockApi({ "GET /accounts/{account_id}/balance/history": ok(history), "GET /forecast": () => ok(reply) });
    const { queryClient } = renderWithProviders(<Harness account={accountOut()} />);
    const before = await screen.findByRole("img");
    const old = screen.getByTestId("chart-projected").getAttribute("d");

    const refetched = deferred<void>();
    reply = ninety();
    void queryClient.invalidateQueries({ queryKey: ["forecast"] }).then(() => refetched.resolve());
    expect(screen.getByRole("img")).not.toHaveClass("opacity-50");
    await refetched.promise;
    // New figures in the same chart: no replay.
    await waitFor(() => expect(screen.getByTestId("chart-projected").getAttribute("d")).not.toBe(old));
    expect(screen.getByRole("img")).toBe(before);
    expect(before).not.toHaveClass("opacity-50");
  });
});
