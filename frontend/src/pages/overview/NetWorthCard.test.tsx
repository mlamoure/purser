import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import { apiMock, fail, mockApi, ok } from "../../test/api";
import { renderWithProviders } from "../../test/render";
import { routeOverview } from "../../test/overview";
import { netWorthHistoryOut } from "../../test/fixtures";
import { NetWorthCard } from "./NetWorthCard";

const potential = (overrides = {}) => ({
  as_of: "2026-11-17", owned_assets: "1200", liabilities: "200", owned_net_worth: "1000",
  unvested_value: "500", known_unvested_value: "500", potential_assets: "1700",
  potential_net_worth: "1500", complete: true, unvested_awards: 2,
  unknown_quantity_awards: 0, unsupported_currency_awards: 0, unpriced_symbols: [],
  stale_price_symbols: [], oldest_price_as_of: "2026-11-13", next_vest_date: "2027-01-01",
  ...overrides,
});

/** The query of each /networth/history read, in order. */
function historyCalls() {
  return apiMock.GET.mock.calls
    .filter(([path]) => path === "/networth/history")
    .map(([, init]) => (init as { params: { query: { range?: string } } }).params.query);
}

const buttons = (card: HTMLElement) =>
  within(card).queryAllByRole("button").map((b) => b.textContent);

describe("NetWorthCard", () => {
  it("shows the figure, the server's change over a year, and Assets and Liabilities", async () => {
    routeOverview({
      networth: { as_of: "2026-11-17", breakdown: [], net_worth: "1120.00", assets: "1500.00", liabilities: "380.00" },
      history: netWorthHistoryOut(),
    });
    renderWithProviders(<NetWorthCard />);

    const card = await screen.findByRole("region", { name: "Net worth" });
    expect(await within(card).findByText("$1,120.00")).toBeInTheDocument();
    expect(await within(card).findByTestId("networth-change")).toHaveTextContent("+$120.20 (+12.02%) in the past year");
    expect(within(screen.getByRole("region", { name: "Assets" })).getByText("$1,500.00")).toBeInTheDocument();
    // Liabilities read with the same sign as the liability rows (#540).
    expect(within(screen.getByRole("region", { name: "Liabilities" })).getByText("-$380.00")).toBeInTheDocument();
    expect(within(card).getByRole("button", { name: "1Y" })).toHaveAttribute("aria-pressed", "true");
    // The server picks the opening window; the switch offers only what the
    // history covers (#1208).
    expect(historyCalls()).toEqual([{}]);
    expect(buttons(card)).toEqual(["1M", "3M", "6M", "YTD", "1Y", "All"]);
    expect(within(card).getByRole("img", { name: /Net worth in the past year/ })).toBeInTheDocument();
  });

  it("shows a fall in red with its sign", async () => {
    routeOverview({
      history: netWorthHistoryOut({
        points: [{ date: "2025-11-17", net_worth: "500.00" }, { date: "2026-11-17", net_worth: "250.00" }],
        change: "-250.00",
        change_pct: "-50.00",
      }),
    });
    renderWithProviders(<NetWorthCard />);
    const change = await screen.findByTestId("networth-change");
    expect(change).toHaveTextContent("-$250.00 (-50%) in the past year");
    expect(within(change).getByText(/-\$250\.00/)).toHaveClass("text-destructive");
  });

  it("switches the range and reads that window", async () => {
    routeOverview({
      over: {
        "GET /networth/history": (init) =>
          ok(init.params?.query?.range === "ytd" ? netWorthHistoryOut({ range: "ytd", start: "2026-01-01" }) : netWorthHistoryOut()),
      },
    });
    renderWithProviders(<NetWorthCard />);
    await screen.findByTestId("networth-change");
    await userEvent.click(screen.getByRole("button", { name: "YTD" }));
    await waitFor(() => expect(historyCalls().at(-1)).toEqual({ range: "ytd" }));
    expect(await screen.findByText(/this year/)).toBeInTheDocument();
  });

  it("opens at the window the address names", async () => {
    routeOverview({ over: { "GET /networth/history": (init) => ok(netWorthHistoryOut({ range: init.params?.query?.range as "6m" })) } });
    renderWithProviders(<NetWorthCard />, { route: "/?networth=6m" });
    expect(await screen.findByTestId("networth-change")).toHaveTextContent("in the past 6 months");
    expect(historyCalls()).toEqual([{ range: "6m" }]);
    expect(screen.getByRole("button", { name: "6M" })).toHaveAttribute("aria-pressed", "true");
  });

  it("keeps the chart dimmed while a new range loads, then draws it once (#1152)", async () => {
    let release!: () => void;
    const held = new Promise<void>((r) => (release = r));
    routeOverview({
      over: {
        "GET /networth/history": async (init) => {
          if (init.params?.query?.range === "ytd") {
            await held;
            return ok(netWorthHistoryOut({ range: "ytd", start: "2026-01-01" }));
          }
          return ok(netWorthHistoryOut());
        },
      },
    });
    renderWithProviders(<NetWorthCard />);
    await screen.findByTestId("networth-change");
    const before = screen.getByRole("img");
    await userEvent.click(screen.getByRole("button", { name: "YTD" }));
    await waitFor(() => expect(historyCalls().at(-1)).toEqual({ range: "ytd" }));
    // The year's chart stays, dimmed, and still says what it shows; the
    // switch already shows the new choice.
    expect(screen.getByRole("img")).toBe(before);
    expect(before).toHaveClass("opacity-50");
    expect(screen.getByTestId("networth-change")).toHaveTextContent("in the past year");
    expect(screen.getByRole("button", { name: "YTD" })).toHaveAttribute("aria-pressed", "true");

    release();
    expect(await screen.findByText(/this year/)).toBeInTheDocument();
    expect(screen.getByRole("img")).not.toBe(before);
    expect(screen.getByRole("img")).not.toHaveClass("opacity-50");
  });

  it("presses the default window at once when it is chosen again, while it loads", async () => {
    let release!: () => void;
    const held = new Promise<void>((r) => (release = r));
    routeOverview({
      over: {
        "GET /networth/history": async (init) => {
          if (init.params?.query?.range === "6m") return ok(netWorthHistoryOut({ range: "6m", start: "2026-05-17" }));
          await held;
          return ok(netWorthHistoryOut());
        },
      },
    });
    renderWithProviders(<NetWorthCard />, { route: "/?networth=6m" });
    await screen.findByText(/in the past 6 months/);
    await userEvent.click(screen.getByRole("button", { name: "1Y" }));
    // The default leaves the address; its read is the one without a range.
    await waitFor(() => expect(historyCalls().at(-1)).toEqual({}));
    expect(screen.getByRole("button", { name: "1Y" })).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByRole("img")).toHaveClass("opacity-50");
    release();
    expect(await screen.findByText(/in the past year/)).toBeInTheDocument();
  });

  it("offers only the windows a short history covers, and opens at All", async () => {
    routeOverview({
      history: netWorthHistoryOut({
        range: "all",
        start: "2026-10-08",
        history_start: "2026-10-08",
        ranges: ["1m", "all"],
        points: [{ date: "2026-10-08", net_worth: "0.00" }, { date: "2026-11-17", net_worth: "20.00" }],
        change: "20.00",
        change_pct: null,
      }),
    });
    renderWithProviders(<NetWorthCard />);
    const card = await screen.findByRole("region", { name: "Net worth" });
    // From zero a percent means nothing; the amount speaks alone.
    expect(await within(card).findByTestId("networth-change")).toHaveTextContent("+$20.00 since Oct 8, 2026");
    expect(buttons(card)).toEqual(["1M", "All"]);
    expect(within(card).getByRole("button", { name: "All" })).toHaveAttribute("aria-pressed", "true");
  });

  it("reaches back past ten years, with 5Y and 10Y offered", async () => {
    routeOverview({
      over: {
        "GET /networth/history": (init) =>
          ok(
            netWorthHistoryOut({
              range: (init.params?.query?.range as "all" | undefined) ?? "1y",
              history_start: "2003-04-01",
              ranges: ["1m", "3m", "6m", "ytd", "1y", "5y", "10y", "all"],
              ...(init.params?.query?.range === "all"
                ? {
                    start: "2003-04-01",
                    interval_days: 30,
                    points: [{ date: "2003-04-01", net_worth: "1000.00" }, { date: "2026-11-17", net_worth: "1500.00" }],
                    change: "500.00",
                    change_pct: "50.00",
                  }
                : {}),
            }),
          ),
      },
    });
    renderWithProviders(<NetWorthCard />);
    const card = await screen.findByRole("region", { name: "Net worth" });
    await within(card).findByTestId("networth-change");
    expect(buttons(card)).toEqual(["1M", "3M", "6M", "YTD", "1Y", "5Y", "10Y", "All"]);
    await userEvent.click(within(card).getByRole("button", { name: "All" }));
    expect(await within(card).findByText(/since Apr 1, 2003/)).toBeInTheDocument();
    expect(historyCalls().at(-1)).toEqual({ range: "all" });
  });

  it("shows no switch when the history covers one window", async () => {
    routeOverview({
      history: netWorthHistoryOut({
        range: "all",
        start: "2026-11-01",
        history_start: "2026-11-01",
        ranges: ["all"],
        points: [{ date: "2026-11-01", net_worth: "5.00" }, { date: "2026-11-17", net_worth: "20.00" }],
        change: "15.00",
        change_pct: "300.00",
      }),
    });
    renderWithProviders(<NetWorthCard />);
    const card = await screen.findByRole("region", { name: "Net worth" });
    expect(await within(card).findByTestId("networth-change")).toHaveTextContent("since Nov 1, 2026");
    expect(within(card).queryByRole("group", { name: "Range" })).not.toBeInTheDocument();
    expect(buttons(card)).toEqual([]);
  });

  it("says there is no history without any transaction, never an empty chart", async () => {
    routeOverview();
    renderWithProviders(<NetWorthCard />);
    expect(await screen.findByText(/No transactions yet/)).toBeInTheDocument();
    expect(screen.queryByRole("img")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "All" })).not.toBeInTheDocument();
  });

  it("draws no chart and no change from a single data point", async () => {
    routeOverview({
      history: netWorthHistoryOut({ points: [{ date: "2026-11-17", net_worth: "20.00" }], ranges: ["all"], range: "all" }),
    });
    renderWithProviders(<NetWorthCard />);
    expect(await screen.findByText("Not enough history yet to draw a trend.")).toBeInTheDocument();
    expect(screen.queryByRole("img")).not.toBeInTheDocument();
    expect(screen.queryByTestId("networth-change")).not.toBeInTheDocument();
  });

  it("shows a failed history read as an error", async () => {
    routeOverview({ over: { "GET /networth/history": fail(500, "database unavailable") } });
    renderWithProviders(<NetWorthCard />);
    expect(await screen.findByText("Could not load the net worth history: database unavailable")).toBeInTheDocument();
  });
});

describe("NetWorthCard — including unvested", () => {
  it("keeps the unvested scenario under the totals, with expandable award detail", async () => {
    routeOverview();
    mockApi({ "GET /networth/potential": ok(potential()) });
    renderWithProviders(<NetWorthCard />);
    const block = await screen.findByRole("group", { name: "Including unvested" });
    expect(within(block).getByText("$1,500.00")).toBeInTheDocument();
    expect(within(block).getByText("$1,700.00")).toBeInTheDocument();
    const detail = within(block).getByText("Unvested stock: $500.00").closest("details")!;
    expect(detail).not.toHaveAttribute("open");
    await userEvent.click(within(block).getByText("Unvested stock: $500.00"));
    expect(detail).toHaveAttribute("open");
    expect(within(block).getByText(/before tax withholding/)).toBeInTheDocument();
    expect(within(block).getByText(/Next scheduled vest: Jan 1, 2027/)).toBeInTheDocument();
  });

  it("keeps missing values unknown and identifies partial and stale valuations", async () => {
    routeOverview();
    mockApi({ "GET /networth/potential": ok(potential({
      complete: false, unvested_value: null, potential_assets: null, potential_net_worth: null,
      unknown_quantity_awards: 1, unpriced_symbols: ["MISS"], stale_price_symbols: ["OLD"],
    })) });
    renderWithProviders(<NetWorthCard />);
    expect(await screen.findByText("Valuation incomplete")).toBeInTheDocument();
    await userEvent.click(screen.getByText(/Unvested stock:/));
    expect(screen.getByText(/Known priced awards/)).toHaveTextContent("$500.00");
    expect(screen.getByText(/Known priced awards/)).toHaveTextContent("MISS");
    expect(screen.getByText(/Stale prices: OLD/)).toBeInTheDocument();
    expect(screen.queryByText("$1,500.00")).not.toBeInTheDocument();
  });

  it("hides the block entirely when there are no unvested awards", async () => {
    routeOverview();
    renderWithProviders(<NetWorthCard />);
    await screen.findByRole("region", { name: "Assets" });
    await waitFor(() => expect(apiMock.GET).toHaveBeenCalledWith("/networth/potential"));
    expect(screen.queryByText("Including unvested")).not.toBeInTheDocument();
  });

  it("shows a read error instead of reporting zero awards", async () => {
    routeOverview({ over: { "GET /networth/potential": fail(503, "Award values unavailable") } });
    renderWithProviders(<NetWorthCard />);
    expect(await screen.findByText("Unvested values unavailable: Award values unavailable")).toBeInTheDocument();
  });
});
