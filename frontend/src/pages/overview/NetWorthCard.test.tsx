import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import { apiMock, fail, mockApi, ok } from "../../test/api";
import { renderWithProviders } from "../../test/render";
import { routeOverview, txRow } from "../../test/overview";
import { NetWorthCard, rangeStart } from "./NetWorthCard";

const point = (as_of: string, net_worth: string) => ({ as_of, net_worth, assets: net_worth, liabilities: "0" });

const potential = (overrides = {}) => ({
  as_of: "2026-11-17", owned_assets: "1200", liabilities: "200", owned_net_worth: "1000",
  unvested_value: "500", known_unvested_value: "500", potential_assets: "1700",
  potential_net_worth: "1500", complete: true, unvested_awards: 2,
  unknown_quantity_awards: 0, unsupported_currency_awards: 0, unpriced_symbols: [],
  stale_price_symbols: [], oldest_price_as_of: "2026-11-13", next_vest_date: "2027-01-01",
  ...overrides,
});

function seriesCalls() {
  return apiMock.GET.mock.calls
    .filter(([path]) => path === "/networth/series")
    .map(([, init]) => (init as { params: { query: { start: string; end: string } } }).params.query);
}

describe("rangeStart", () => {
  it("counts months back from the ledger day, clamped to shorter months", () => {
    expect(rangeStart("1m", "2026-03-31", null)).toBe("2026-02-28");
    expect(rangeStart("3m", "2026-11-17", null)).toBe("2026-08-17");
    expect(rangeStart("6m", "2026-11-17", null)).toBe("2026-05-17");
    expect(rangeStart("1y", "2026-11-17", null)).toBe("2025-11-17");
    expect(rangeStart("ytd", "2026-11-17", null)).toBe("2026-01-01");
  });
  it("starts All at the oldest transaction, within the series cap", () => {
    expect(rangeStart("all", "2026-11-17", "2019-04-02")).toBe("2019-04-02");
    expect(rangeStart("all", "2026-11-17", null)).toBeNull();
    expect(rangeStart("all", "2026-11-17", "1990-01-01")).toBe("2016-11-19");
  });
});

describe("NetWorthCard", () => {
  it("shows the figure, the change over a year as exact decimals, and Assets and Liabilities", async () => {
    routeOverview({
      networth: { as_of: "2026-11-17", breakdown: [], net_worth: "1120.00", assets: "1500.00", liabilities: "380.00" },
      series: [point("2025-11-17", "1000.10"), point("2026-05-17", "900.00"), point("2026-11-17", "1120.30")],
    });
    renderWithProviders(<NetWorthCard />);

    const card = await screen.findByRole("region", { name: "Net worth" });
    expect(await within(card).findByText("$1,120.00")).toBeInTheDocument();
    // 1120.30 - 1000.10 = 120.20, 12% of the first point.
    expect(await within(card).findByTestId("networth-change")).toHaveTextContent("+$120.20 (+12%) in the past year");
    expect(within(screen.getByRole("region", { name: "Assets" })).getByText("$1,500.00")).toBeInTheDocument();
    // Liabilities read with the same sign as the liability rows (#540).
    expect(within(screen.getByRole("region", { name: "Liabilities" })).getByText("-$380.00")).toBeInTheDocument();
    expect(within(card).getByRole("button", { name: "1Y" })).toHaveAttribute("aria-pressed", "true");
    expect(seriesCalls()).toEqual([{ start: "2025-11-17", end: "2026-11-17" }]);
    expect(within(card).getByRole("img", { name: /Net worth in the past year/ })).toBeInTheDocument();
  });

  it("shows a fall in red with its sign", async () => {
    routeOverview({ series: [point("2025-11-17", "500.00"), point("2026-11-17", "250.00")] });
    renderWithProviders(<NetWorthCard />);
    const change = await screen.findByTestId("networth-change");
    expect(change).toHaveTextContent("-$250.00 (-50%) in the past year");
    expect(within(change).getByText(/-\$250\.00/)).toHaveClass("text-destructive");
  });

  it("switches the range and reads that window", async () => {
    routeOverview({ series: [point("2026-10-17", "10.00"), point("2026-11-17", "20.00")] });
    renderWithProviders(<NetWorthCard />);
    await screen.findByTestId("networth-change");
    await userEvent.click(screen.getByRole("button", { name: "YTD" }));
    await waitFor(() => expect(seriesCalls().at(-1)).toEqual({ start: "2026-01-01", end: "2026-11-17" }));
    expect(await screen.findByText(/this year/)).toBeInTheDocument();
  });

  it("keeps the chart dimmed while a new range loads, then draws it once (#1152)", async () => {
    let release!: () => void;
    const held = new Promise<void>((r) => (release = r));
    routeOverview({
      over: {
        "GET /networth/series": async (init) => {
          if (init.params?.query?.start === "2026-01-01") {
            await held;
            return ok([point("2026-01-01", "5.00"), point("2026-11-17", "20.00")]);
          }
          return ok([point("2025-11-17", "10.00"), point("2026-11-17", "20.00")]);
        },
      },
    });
    renderWithProviders(<NetWorthCard />);
    await screen.findByTestId("networth-change");
    const before = screen.getByRole("img");
    await userEvent.click(screen.getByRole("button", { name: "YTD" }));
    await waitFor(() => expect(seriesCalls().at(-1)).toEqual({ start: "2026-01-01", end: "2026-11-17" }));
    // The year's chart stays, dimmed, and still says what it shows.
    expect(screen.getByRole("img")).toBe(before);
    expect(before).toHaveClass("opacity-50");
    expect(screen.getByTestId("networth-change")).toHaveTextContent("in the past year");

    release();
    expect(await screen.findByText(/this year/)).toBeInTheDocument();
    expect(screen.getByRole("img")).not.toBe(before);
    expect(screen.getByRole("img")).not.toHaveClass("opacity-50");
  });

  it("starts All at the oldest transaction", async () => {
    const recent = [txRow({ id: "new", date: "2026-11-16" }), txRow({ id: "mid", date: "2024-02-01" }), txRow({ id: "old", date: "2022-06-09" })];
    routeOverview({ recent, series: [point("2022-06-09", "0.00"), point("2026-11-17", "20.00")] });
    renderWithProviders(<NetWorthCard />);
    await screen.findByTestId("networth-change");
    await userEvent.click(screen.getByRole("button", { name: "All" }));
    await waitFor(() => expect(seriesCalls().at(-1)).toEqual({ start: "2022-06-09", end: "2026-11-17" }));
    // From zero a percent means nothing; the amount speaks alone.
    expect(await screen.findByTestId("networth-change")).toHaveTextContent("+$20.00 since Jun 9, 2022");
  });

  it("says there is no history for All without any transaction, never an empty chart", async () => {
    routeOverview();
    renderWithProviders(<NetWorthCard />);
    await userEvent.click(await screen.findByRole("button", { name: "All" }));
    expect(await screen.findByText(/No transactions yet/)).toBeInTheDocument();
    expect(screen.queryByRole("img")).not.toBeInTheDocument();
  });

  it("draws no chart and no change from a single data point", async () => {
    routeOverview({ series: [point("2026-11-17", "20.00")] });
    renderWithProviders(<NetWorthCard />);
    expect(await screen.findByText("Not enough history yet to draw a trend.")).toBeInTheDocument();
    expect(screen.queryByRole("img")).not.toBeInTheDocument();
    expect(screen.queryByTestId("networth-change")).not.toBeInTheDocument();
  });

  it("shows a failed history read as an error", async () => {
    routeOverview({ over: { "GET /networth/series": fail(500, "database unavailable") } });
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
