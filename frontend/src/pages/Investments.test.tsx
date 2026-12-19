import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vitest";
import { HOLDINGS_VIEW_KEY } from "../components/HoldingsTable";
import { COLUMN_SETS_KEY } from "../lib/holdingColumns";
import { apiMock, mockApi, ok, type CallInit } from "../test/api";
import { allocationHistoryOut, allocationOut, taxSalesOut, taxSummaryOut, taxUnsoldOut, holdingLine, performanceOut, priceStatusOut, portfolioAccountOut, portfolioOut } from "../test/fixtures";
import { renderWithProviders } from "../test/render";
import { focusTip } from "../test/tooltip";
import Investments from "./Investments";
import { pickedItem } from "../agent-ui/Pickable";

/** Synthetic accounts: a taxable brokerage account from the feed, a
 * hand-tracked stock plan with lots, and an IRA. */
const line = (over: Parameters<typeof holdingLine>[0] = {}) => ({
  ...holdingLine(over),
  manual_price: false,
  short_term_gain: null,
  long_term_gain: null,
});

const brokerage = portfolioAccountOut({
  account_id: "a-1",
  name: "Example Brokerage",
  total: "1000.0000",
  unrealized_gain: "100.0000",
  lines: [
    line({ symbol: "ACME", name: "Example Index Fund", market_value: "500.0000", quantity: "10.000000",
      price: "50.000000", cost_basis: "400.0000", unrealized_gain: "100.0000", gain_pct: "25.00", weight_pct: "50.00" }),
    { ...line({ symbol: "PLANX", market_value: "240.0000", stale_price: true }), manual_price: true },
    line({ symbol: "TRUSTX", price: null, market_value: null, no_price: true }),
  ],
});
const plan = portfolioAccountOut({
  account_id: "a-2",
  name: "Example Stock Plan",
  source: "manual",
  investment_kind: "stock_plan",
  total: "3000.0000",
  lines: [
    {
      ...line({ symbol: "EXCO", name: "Example Corp", source: "manual", position_id: "pos-1", open_lots: 2,
        market_value: "3000.0000", cost_basis: "2000.0000", unrealized_gain: "1000.0000" }),
      short_term_gain: "250.0000",
      long_term_gain: "750.0000",
    },
  ],
});
const ira = portfolioAccountOut({
  account_id: "a-3",
  source: "feed",
  name: "Example IRA",
  investment_kind: "traditional_ira",
  investment_group: "retirement",
  tax_treatment: "tax_deferred",
  total: "2000.0000",
  lines: [line({ symbol: "ACME", market_value: "2000.0000", quantity: "40.000000" })],
});

const byAccount = portfolioOut([plan, brokerage, ira], { stale_price: 1, no_price: 1 });
const acrossAccounts = {
  ...byAccount,
  group_by: "holding",
  sections: [{
    key: "all", account_ids: ["a-2", "a-3", "a-1"], currency: "USD", total: "6000.0000", unrealized_gain: null,
    holdings: [{
      symbol: "ACME", currency: "USD", name: "Example Index Fund", kind: "security", quantity: "50",
      price: "50.000000", market_value: "2500.0000", cost_basis: "400.0000", unrealized_gain: "100.0000",
      gain_pct: "25.00", weight_pct: "41.67", short_term_gain: null, long_term_gain: null,
      account_ids: ["a-3", "a-1"], manual_price: false, stale_price: false, no_price: false,
      unpriceable: false, value_out_of_range: false,
      parts: [{ account_id: "a-3", line: 0, weight_pct: "33.33" }, { account_id: "a-1", line: 0, weight_pct: "8.33" }],
    }],
  }],
};

const lots = {
  lots: [
    { id: "lot-1", acquired_on: "2023-03-01", acquisition: "rsu_vest", plan: "Example grant", term: "long",
      long_on: null, remaining: "40", market_value: "2400.0000", current_basis_per_share: "40.00",
      remaining_basis: "1600.0000", unrealized_gain: "800.0000", gain_pct: "50.00" },
  ],
  summary: { unallocated_quantity: "2.5", open_lots: 1 },
  unallocated_value: "150.0000",
  total: 1,
  next_cursor: null,
  position: {},
};

function routes(replies: { byAccount?: object; acrossAccounts?: object } = {}) {
  mockApi({
    "GET /investments/performance": ok(performanceOut()),
    "GET /holdings/portfolio": (init: CallInit) => ok(
      init.params?.query?.group_by === "account" ? replies.byAccount ?? byAccount : replies.acrossAccounts ?? acrossAccounts,
    ),
    "GET /positions/{position_id}/lots": ok(lots),
  });
}

const rowOf = (text: string) => screen.getAllByRole("row").find((r) => r.textContent?.includes(text))!;
const lastQuery = () => apiMock.GET.mock.calls.filter(([path]) => path === "/holdings/portfolio").at(-1)?.[1]?.params?.query;

beforeEach(() => window.localStorage.clear());

describe("Investments (#1343)", () => {
  it("lists the accounts under their groups, each with its kind, tax type, gain and total", async () => {
    routes();
    renderWithProviders(<Investments />, { route: "/investments" });
    expect(await screen.findByRole("heading", { name: "Investments", level: 1 })).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "Holdings" })).toHaveAttribute("aria-selected", "true");
    const heading = await screen.findByRole("rowheader", { name: /^Brokerage · 2 accounts/ });
    expect(heading).toHaveTextContent("$2,400.00");
    expect(screen.getByRole("rowheader", { name: /^Retirement · 1 account/ })).toBeInTheDocument();
    const header = rowOf("Example Stock Plan");
    expect(within(header).getByText("Stock plan")).toBeInTheDocument();
    expect(within(header).getAllByText("Taxable")).toHaveLength(1);
    expect(within(header).getByText("$3,000.00")).toBeInTheDocument();
    expect(header).toHaveTextContent("Entered in Purser");
    expect(rowOf("Example IRA")).toHaveTextContent("From SimpleFIN");
    expect(within(rowOf("Example IRA")).getByText("Tax-deferred")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Example Brokerage" })).toHaveAttribute("href", "/accounts/a-1");
    expect(screen.getByRole("link", { name: "TRUSTX" })).toHaveAttribute("href", "/accounts/a-1/holdings/TRUSTX");
    expect(await focusTip(within(rowOf("PLANX")).getByText("manual price"))).toHaveTextContent("This price was entered by hand");
    expect(within(rowOf("PLANX")).getByText("stale")).toBeInTheDocument();
    expect(within(rowOf("TRUSTX")).getByText("no price")).toBeInTheDocument();
    expect(screen.getByRole("note")).toHaveTextContent("1 holding(s) with a stale price. 1 holding(s) with no price.");
    expect(lastQuery()).toEqual({ group_by: "account" });
  });

  it("opens a holding to its lots, and shows the shares outside a lot without a gain", async () => {
    routes();
    const { user } = renderWithProviders(<Investments />, { route: "/investments" });
    await user.click(await screen.findByRole("button", { name: "Show or hide EXCO's 2 lots" }));
    expect(await screen.findByText("Mar 1, 2023")).toBeInTheDocument();
    expect(rowOf("Mar 1, 2023")).toHaveTextContent("Example grant");
    expect(rowOf("Mar 1, 2023")).toHaveTextContent("Long");
    const outside = rowOf("Not in a lot");
    expect(outside).toHaveTextContent("$150.00");
    expect(outside).toHaveTextContent("basis unknown");
    expect(apiMock.GET).toHaveBeenCalledWith("/positions/{position_id}/lots", {
      params: { path: { position_id: "pos-1" }, query: { limit: 200 } },
    });
  });

  it("shows each lot's return since it was bought under the Performance columns (#1344)", async () => {
    routes();
    mockApi({
      "GET /positions/{position_id}/lots": (init: CallInit) => ok(init.params?.query?.returns
        ? { ...lots, lots: lots.lots.map((l) => ({ ...l, total_return: { value: "18.20", basis: "yearly" } })) }
        : lots),
    });
    const { user } = renderWithProviders(<Investments />, { route: "/investments" });
    await user.click(within(await screen.findByRole("group", { name: "Columns" })).getByRole("button", { name: "Performance" }));
    await user.click(await screen.findByRole("button", { name: "Show or hide EXCO's 2 lots" }));
    await screen.findByText("Mar 1, 2023");
    await waitFor(() => expect(within(rowOf("Mar 1, 2023")).getByText("18.2%/yr")).toBeInTheDocument());
    // Marked as since bought: not the period's return in the same column.
    expect(rowOf("Mar 1, 2023")).toHaveTextContent("18.2%/yrsince bought");
    expect(apiMock.GET).toHaveBeenCalledWith("/positions/{position_id}/lots", {
      params: { path: { position_id: "pos-1" }, query: { limit: 200, returns: true, benchmark: "none" } },
    });
    // The shares outside a lot have no return.
    expect(within(rowOf("Not in a lot")).queryByText(/%/)).not.toBeInTheDocument();
  });

  it("shows the tax columns, with the term split only where lots give it", async () => {
    routes();
    const { user } = renderWithProviders(<Investments />, { route: "/investments" });
    await user.click(await screen.findByRole("button", { name: "Tax" }));
    expect(screen.getByRole("columnheader", { name: "Short-term" })).toBeInTheDocument();
    expect(within(rowOf("EXCO")).getByText("+$250.00")).toBeInTheDocument();
    expect(within(rowOf("EXCO")).getByText("+$750.00")).toBeInTheDocument();
    // A feed line has no lots: its term is unknown, never zero.
    expect(within(rowOf("ACME")).getAllByText("—")).toHaveLength(2);
    expect(JSON.parse(window.localStorage.getItem(HOLDINGS_VIEW_KEY)!)).toMatchObject({ columns: "tax" });
  });

  it("groups by holding across accounts, opening to the accounts that hold it", async () => {
    routes();
    const { user } = renderWithProviders(<Investments />, { route: "/investments" });
    await user.click(await screen.findByRole("button", { name: "Holding" }));
    await waitFor(() => expect(lastQuery()).toEqual({ group_by: "holding" }));
    const acme = await screen.findByRole("button", { name: "Show or hide ACME's 2 accounts" });
    expect(rowOf("2 accounts")).toHaveTextContent("$2,500.00");
    expect(rowOf("2 accounts")).toHaveTextContent("41.67%");
    await user.click(acme);
    expect(screen.getByRole("link", { name: "Example IRA" })).toHaveAttribute("href", "/accounts/a-3/holdings/ACME");
    // An account's line under the holding carries its weight within the scope.
    expect(rowOf("Traditional IRA")).toHaveTextContent("33.33%");
    expect(screen.getByRole("link", { name: "Example Brokerage" })).toHaveAttribute("href", "/accounts/a-1/holdings/ACME");
  });

  it("keeps showing the last grouping while the next one loads", async () => {
    let release: () => void = () => {};
    const pending = new Promise<void>((resolve) => { release = resolve; });
    mockApi({
      "GET /holdings/portfolio": async (init: CallInit) => {
        if (init.params?.query?.group_by === "account") return ok(byAccount);
        await pending;
        return ok(acrossAccounts);
      },
      "GET /positions/{position_id}/lots": ok(lots),
      "GET /investments/performance": ok(performanceOut()),
      });
    const { user } = renderWithProviders(<Investments />, { route: "/investments" });
    await user.click(await screen.findByRole("button", { name: "Holding" }));
    // Still the accounts, never the new grouping over the old data.
    expect(screen.getByRole("link", { name: "Example Stock Plan" })).toBeInTheDocument();
    release();
    expect(await screen.findByRole("button", { name: "Show or hide ACME's 2 accounts" })).toBeInTheDocument();
  });

  it("keeps both terms at phone width in the Tax columns", async () => {
    routes();
    const { user } = renderWithProviders(<Investments />, { route: "/investments" });
    await user.click(await screen.findByRole("button", { name: "Tax" }));
    expect(screen.getByRole("columnheader", { name: "Short-term" })).not.toHaveClass("hidden");
    expect(screen.getByRole("columnheader", { name: "Long-term" })).not.toHaveClass("hidden");
    expect(screen.getByRole("columnheader", { name: "Cost basis" })).toHaveClass("hidden");
  });

  it("names no provider for a feed account with no bank connection", async () => {
    routes({ byAccount: portfolioOut([portfolioAccountOut({ account_id: "a-9", name: "Unconnected", feed_provider: null })]) });
    renderWithProviders(<Investments />, { route: "/investments" });
    const header = await screen.findByRole("link", { name: "Unconnected" });
    const row = header.closest("tr")!;
    expect(row).not.toHaveTextContent("From");
    expect(row).toHaveTextContent("as of Nov 20, 2026");
  });

  it("finds a holding by symbol or name", async () => {
    routes();
    const { user } = renderWithProviders(<Investments />, { route: "/investments" });
    await user.type(await screen.findByRole("searchbox", { name: "Find a holding" }), "example corp");
    expect(screen.getByText("EXCO")).toBeInTheDocument();
    expect(screen.queryByText("PLANX")).not.toBeInTheDocument();
    expect(screen.queryByText("Example IRA")).not.toBeInTheDocument();
    await user.clear(screen.getByRole("searchbox", { name: "Find a holding" }));
    await user.type(screen.getByRole("searchbox", { name: "Find a holding" }), "nothing like it");
    expect(screen.getByText("No holding matches.")).toBeInTheDocument();
  });

  it("scopes to an account group and remembers the choice", async () => {
    routes();
    const { user } = renderWithProviders(<Investments />, { route: "/investments" });
    await user.click(await screen.findByRole("button", { name: "All accounts" }));
    const retirement = await screen.findByRole("menuitemradio", { name: "Retirement" });
    expect(screen.getByRole("menuitemradio", { name: "All accounts" })).toHaveAttribute("aria-checked", "true");
    await user.click(retirement);
    await waitFor(() => expect(lastQuery()).toEqual({ group: "retirement", group_by: "account" }));
    expect(screen.getByRole("button", { name: "Retirement accounts" })).toBeInTheDocument();
    expect(JSON.parse(window.localStorage.getItem(HOLDINGS_VIEW_KEY)!)).toMatchObject({ scope: "retirement" });
  });

  it("collapses an account's holdings", async () => {
    routes();
    const { user } = renderWithProviders(<Investments />, { route: "/investments" });
    await user.click(await screen.findByRole("button", { name: "Show or hide Example IRA" }));
    expect(screen.getByText("Example IRA")).toBeInTheDocument();
    expect(screen.getAllByText("ACME")).toHaveLength(1);
  });

  it("says when there is nothing to show", async () => {
    routes({ byAccount: portfolioOut([], { totals: [] }) });
    renderWithProviders(<Investments />, { route: "/investments" });
    expect(await screen.findByText("No brokerage accounts yet.")).toBeInTheDocument();
  });

});

const perfQuery = () => apiMock.GET.mock.calls.filter(([path]) => path === "/investments/performance").at(-1)?.[1]?.params?.query;

describe("Investments, value and performance columns (#1344)", () => {
  it("heads the Holdings tab with the total, the period's gain after what was added, and the value chart", async () => {
    routes();
    const { user } = renderWithProviders(<Investments />, { route: "/investments" });
    const hero = await screen.findByRole("region", { name: "Value" });
    expect(await within(hero).findByText("$17,234.56")).toBeInTheDocument();
    expect(hero).toHaveTextContent("+$1,234.56 (8.12%) gained in the past year, after $6,000.00 you added");
    const putIn = within(hero).getByText("Starting value plus money added").closest<HTMLElement>("[tabindex]")!;
    // The key explains itself (#1490).
    expect((await focusTip(putIn)).textContent).toBe(
      "The value with the market taken out: the gap above it is your gain.",
    );
    // The gap between the lines carries the server's gain at the right edge.
    expect(within(hero).getByTestId("chart-gap")).toHaveTextContent("+$1,235 gain");
    expect(perfQuery()).toEqual({ period: "1y", chart: true });
    await user.click(within(hero).getByRole("button", { name: "3Y" }));
    await waitFor(() => expect(perfQuery()).toEqual({ period: "3y", chart: true }));
    expect(JSON.parse(window.localStorage.getItem(HOLDINGS_VIEW_KEY)!)).toMatchObject({ period: "3y" });
  });

  it("makes the hero's chart and its gain picks for the agent (#1344 E)", async () => {
    routes();
    renderWithProviders(<Investments />, { route: "/investments" });
    const hero = await screen.findByRole("region", { name: "Value" });
    const anchorAt = (node: Element) => pickedItem(node.closest<HTMLElement>("[data-agent-pickable]")!)?.anchor;
    expect(anchorAt(await within(hero).findByText("$17,234.56"))).toEqual({
      kind: "chart", chart: "investment_performance", range: { start: "2025-11-21", end: "2026-11-20" },
      benchmark: [], mode: "value", series: ["value", "starting value plus money added"],
    });
    expect(anchorAt(within(hero).getByText(/gained in the past year/))).toEqual({ kind: "figure", figure: "your_gain", period: "1y" });
  });

  it("dims the hero's figures while the next period loads", async () => {
    let release: () => void = () => {};
    const pending = new Promise<void>((resolve) => { release = resolve; });
    routes();
    mockApi({
      "GET /investments/performance": async (init: CallInit) => {
        if (init.params?.query?.period === "3y") await pending;
        return ok(performanceOut());
      },
    });
    const { user } = renderWithProviders(<Investments />, { route: "/investments" });
    const hero = await screen.findByRole("region", { name: "Value" });
    const total = await within(hero).findByText("$17,234.56");
    await user.click(within(hero).getByRole("button", { name: "3Y" }));
    expect(total.parentElement).toHaveAttribute("aria-busy", "true");
    expect(total.parentElement).toHaveClass("opacity-50");
    release();
    await waitFor(() => expect(total.parentElement).not.toHaveAttribute("aria-busy"));
  });

  it("says what was taken out when withdrawals outweigh deposits", async () => {
    routes();
    mockApi({
      "GET /investments/performance": ok(performanceOut({
        figures: { ...performanceOut().figures!, money_added: "-500.0000", gain: "-20.0000" },
      })),
    });
    renderWithProviders(<Investments />, { route: "/investments" });
    const hero = await screen.findByRole("region", { name: "Value" });
    await waitFor(() => expect(hero).toHaveTextContent("-$20.00 (8.12%) lost in the past year, after $500.00 you took out"));
  });

  it("shows the Performance columns for the hero's period, against the benchmark", async () => {
    const perf = { gain: "80.0000", return: { value: "16.40", basis: "whole_period" as const }, basis: "420.0000", added: "120.0000", vs_benchmark_points: "7.00" };
    const withPerf = portfolioOut([portfolioAccountOut({
      account_id: "a-1", name: "Example Brokerage", total: "1000.0000",
      performance: { gain: "95.5000", return: { value: "10.60", basis: "whole_period" as const }, basis: "904.5000", added: "-95.5000", vs_benchmark_points: "1.20" },
      lines: [
        { ...line({ symbol: "ACME", market_value: "500.0000" }), performance: perf },
        { ...line({ symbol: "NEWCO", market_value: "100.0000" }),
          performance: { gain: null, return: { value: null, basis: "whole_period", reason: "no_total_return" }, basis: "100.0000", added: "0.0000", reason: "no_total_return" } },
      ],
    })], { benchmark: { symbol: "SPY", as_of: "2026-11-20", reason: null } });
    routes({ byAccount: withPerf });
    const { user } = renderWithProviders(<Investments />, { route: "/investments" });
    await user.click(await screen.findByRole("button", { name: "Performance" }));
    await waitFor(() => expect(lastQuery()).toEqual({ group_by: "account", period: "1y" }));
    expect(await screen.findByRole("columnheader", { name: "vs SPY" })).toBeInTheDocument();
    // At phone width Value and the return stay, so cash and the account row
    // keep a figure.
    expect(screen.getByRole("columnheader", { name: "Value" })).not.toHaveClass("hidden");
    expect(screen.getByRole("columnheader", { name: "Your return" })).not.toHaveClass("hidden");
    expect(screen.getByRole("columnheader", { name: "You added" })).toHaveClass("hidden");
    expect(screen.getByRole("columnheader", { name: "Gain" })).toHaveClass("hidden");
    const acme = rowOf("ACME");
    expect(acme).toHaveTextContent("+$120.00");
    expect(acme).toHaveTextContent("+$80.00");
    expect(acme).toHaveTextContent("16.4%");
    expect(acme).toHaveTextContent("+7 pts");
    // Nothing added in the period: a dash, not $0.00.
    expect(within(rowOf("NEWCO")).getAllByRole("cell")[2]).toHaveTextContent("—");
    expect(await focusTip(within(rowOf("NEWCO")).getAllByText("—")[1])).toHaveTextContent("no dividend data for a day");
    // The account's own figures for the period, in the same columns, not its
    // lifetime gain.
    const header = screen.getByRole("link", { name: "Example Brokerage" }).closest("tr")!;
    expect(within(header).getAllByRole("cell").map((c) => c.textContent)).toEqual(
      [expect.stringContaining("Example Brokerage"), "$1,000.00", "-$95.50", "+$95.50", "10.6%", "+1.2 pts"],
    );
    expect(JSON.parse(window.localStorage.getItem(HOLDINGS_VIEW_KEY)!)).toMatchObject({ columns: "performance" });
  });

  it("says why the Performance columns compare with nothing", async () => {
    const line0 = { ...line({ symbol: "ACME", market_value: "500.0000" }),
      performance: { gain: "80.0000", return: { value: "16.40", basis: "whole_period" as const }, basis: "420.0000", added: "0.0000", reason: null } };
    routes({ byAccount: portfolioOut([portfolioAccountOut({ account_id: "a-1", name: "Example Brokerage", lines: [line0] })],
      { benchmark: { symbol: "SPY", as_of: null, reason: "no_provider" } }) });
    const { user } = renderWithProviders(<Investments />, { route: "/investments" });
    await user.click(await screen.findByRole("button", { name: "Performance" }));
    await screen.findByRole("columnheader", { name: "vs SPY" });
    const cells = within(rowOf("ACME")).getAllByRole("cell");
    expect(await focusTip(within(cells.at(-1)!).getByText("—"))).toHaveTextContent("no market-data provider");
  });

  it("says the Performance columns are loading, over the last table dimmed", async () => {
    let release: () => void = () => {};
    const pending = new Promise<void>((resolve) => { release = resolve; });
    routes();
    mockApi({
      "GET /holdings/portfolio": async (init: CallInit) => {
        if (init.params?.query?.period) await pending;
        return ok(byAccount);
      },
    });
    const { user } = renderWithProviders(<Investments />, { route: "/investments" });
    await user.click(await screen.findByRole("button", { name: "Performance" }));
    expect(await screen.findByRole("status")).toHaveTextContent("Loading the period's figures…");
    const table = screen.getByRole("region", { name: "Holdings" });
    expect(table).toHaveAttribute("aria-busy", "true");
    expect(table).toHaveClass("opacity-50");
    release();
    await waitFor(() => expect(table).not.toHaveAttribute("aria-busy"));
    expect(screen.queryByText("Loading the period's figures…")).not.toBeInTheDocument();
  });

  it("re-values the page as of a past day", async () => {
    routes();
    renderWithProviders(<Investments />, { route: "/investments" });
    fireEvent.change(await screen.findByLabelText("As of"), { target: { value: "2026-06-30" } });
    await waitFor(() => expect(lastQuery()).toEqual({ group_by: "account", as_of: "2026-06-30" }));
    await waitFor(() => expect(perfQuery()).toEqual({ period: "1y", end: "2026-06-30", chart: true }));
  });

  it("words the hero's window by its end day under an as-of date", async () => {
    routes();
    mockApi({
      "GET /investments/performance": (init: CallInit) => ok(init.params?.query?.end
        ? performanceOut({ period: { start: "2025-07-01", end: "2026-06-30", opening_date: "2025-06-30", yearly: false } })
        : performanceOut()),
    });
    renderWithProviders(<Investments />, { route: "/investments" });
    const hero = await screen.findByRole("region", { name: "Value" });
    await waitFor(() => expect(hero).toHaveTextContent("gained in the past year"));
    fireEvent.change(screen.getByLabelText("As of"), { target: { value: "2026-06-30" } });
    await waitFor(() => expect(hero).toHaveTextContent("gained in the year to Jun 30, 2026, after $6,000.00 you added"));
  });

  it("opens on the Performance tab from the address", async () => {
    routes();
    mockApi({ "GET /prices/status": ok(priceStatusOut()) });
    renderWithProviders(<Investments />, { route: "/investments?tab=performance" });
    expect(await screen.findByRole("tab", { name: "Performance" })).toHaveAttribute("aria-selected", "true");
    expect(await screen.findByRole("region", { name: "Summary" })).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Value" })).not.toBeInTheDocument();
  });

  it("without a target mix for the scope, sends the Performance tab's comparison to Allocation (#1347)", async () => {
    routes();
    const noTarget = {
      symbol: "mix:target", name: "Your target mix", note: "today's target applied to the whole period", legs: [],
      price_only: false, as_of: null, reason: "no_target",
    };
    mockApi({
      "GET /prices/status": ok(priceStatusOut()),
      "GET /investments/performance": ok(performanceOut({ benchmarks: [noTarget] as never })),
      "GET /investments/allocation": ok(allocationOut()),
      "GET /investments/allocation/history": ok(allocationHistoryOut()),
    });
    const { user } = renderWithProviders(<Investments />, { route: "/investments?tab=performance" });
    const note = await screen.findByRole("note", { name: "Your target mix" });
    expect(note).toHaveTextContent("No target mix for All accounts.");
    await user.click(within(note).getByRole("button", { name: "Set one on the Allocation tab" }));
    expect(screen.getByRole("tab", { name: "Allocation" })).toHaveAttribute("aria-selected", "true");
  });

  it("opens the Allocation tab for the scope and the as-of day, its columns remembered (#1345)", async () => {
    routes();
    mockApi({ "GET /investments/allocation": ok(allocationOut()), "GET /investments/allocation/history": ok(allocationHistoryOut()) });
    window.localStorage.setItem(HOLDINGS_VIEW_KEY, JSON.stringify({ scope: "retirement" }));
    const { user } = renderWithProviders(<Investments />, { route: "/investments" });
    fireEvent.change(await screen.findByLabelText("As of"), { target: { value: "2026-06-30" } });
    await user.click(screen.getByRole("tab", { name: "Allocation" }));
    expect(screen.getByRole("tab", { name: "Allocation" })).toHaveAttribute("aria-selected", "true");
    expect(await screen.findByRole("region", { name: "Asset mix" })).toBeInTheDocument();
    const reads = apiMock.GET.mock.calls.filter(([path]) => path === "/investments/allocation").map(([, init]) => init?.params?.query);
    expect(reads).toEqual([{ group: "retirement", as_of: "2026-06-30" }]);
    expect(screen.queryByRole("region", { name: "Value" })).not.toBeInTheDocument();
    const location = screen.getByRole("region", { name: "Where each class sits" });
    await user.click(within(location).getByRole("button", { name: "By account group" }));
    expect(JSON.parse(window.localStorage.getItem(HOLDINGS_VIEW_KEY)!)).toMatchObject({ location: "group" });
  });

  it("opens the Tax tab for the scope, its year in the address (#1346)", async () => {
    routes();
    mockApi({
      "GET /investments/tax": (init: CallInit) => ok(taxSummaryOut({ year: Number(init.params?.query?.year ?? 2026) })),
      "GET /investments/tax/sales": ok(taxSalesOut()),
      "GET /investments/tax/unsold": ok(taxUnsoldOut()),
    });
    window.localStorage.setItem(HOLDINGS_VIEW_KEY, JSON.stringify({ scope: "retirement" }));
    const { user } = renderWithProviders(<Investments />, { route: "/investments?tab=tax&year=2025" });
    expect(await screen.findByRole("tab", { name: "Tax" })).toHaveAttribute("aria-selected", "true");
    expect(await screen.findByRole("region", { name: "Tax figures" })).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Value" })).not.toBeInTheDocument();
    const reads = () => apiMock.GET.mock.calls.filter(([path]) => path === "/investments/tax").map(([, init]) => init?.params?.query);
    expect(reads()).toEqual([{ group: "retirement", year: 2025 }]);
    await user.click(screen.getByRole("button", { name: "2026" }));
    await waitFor(() => expect(reads().at(-1)).toEqual({ group: "retirement", year: 2026 }));
  });

  it("reads the hero's answer once: the Performance tab shows the same one", async () => {
    routes();
    mockApi({ "GET /prices/status": ok(priceStatusOut()) });
    const { user } = renderWithProviders(<Investments />, { route: "/investments" });
    const hero = await screen.findByRole("region", { name: "Value" });
    await within(hero).findByText("$17,234.56");
    const charted = () => apiMock.GET.mock.calls.filter(([path, init]) =>
      path === "/investments/performance" && init?.params?.query?.chart).length;
    expect(charted()).toBe(1);
    await user.click(screen.getByRole("tab", { name: "Performance" }));
    expect(await screen.findByRole("region", { name: "Summary" })).toHaveTextContent("+$1,234.56");
    expect(charted()).toBe(1);
    const panel = screen.getByRole("tabpanel");
    expect(panel).toHaveAttribute("id", "investments-tab-panel");
    expect(panel).toHaveAttribute("aria-labelledby", "investments-performance-tab");
    for (const tab of screen.getAllByRole("tab")) expect(tab).toHaveAttribute("aria-controls", "investments-tab-panel");
  });

  it("says there is nothing to show on the Performance tab with no brokerage accounts", async () => {
    routes({ byAccount: portfolioOut([], { totals: [] }) });
    renderWithProviders(<Investments />, { route: "/investments?tab=performance" });
    expect(await screen.findByText("No brokerage accounts yet.")).toBeInTheDocument();
    expect(apiMock.GET.mock.calls.some(([path]) => path === "/investments/performance")).toBe(false);
  });

  it("shows an as-of day on the Performance tab, where it can be cleared", async () => {
    routes();
    mockApi({ "GET /prices/status": ok(priceStatusOut()) });
    const { user } = renderWithProviders(<Investments />, { route: "/investments" });
    fireEvent.change(await screen.findByLabelText("As of"), { target: { value: "2026-06-30" } });
    await user.click(screen.getByRole("tab", { name: "Performance" }));
    expect(await screen.findByLabelText("To")).toHaveValue("2026-06-30");
    expect(screen.getByRole("button", { name: "Custom" })).toHaveAttribute("aria-pressed", "true");
    await user.click(screen.getByRole("button", { name: "Custom" }));
    // Back to the period to today: its answer is the one the hero read first,
    // so only the breakdown is read again.
    await waitFor(() => expect(perfQuery()).toEqual({ period: "1y", breakdown: "account" }));
    expect(screen.queryByLabelText("To")).not.toBeInTheDocument();
  });

  it("hands a typed as-of day over once it is whole, not on every keystroke", async () => {
    routes();
    renderWithProviders(<Investments />, { route: "/investments" });
    const asOf = await screen.findByLabelText("As of");
    // Chrome sends the year as it is typed: 0002, 0020, 0202, then 2026.
    fireEvent.change(asOf, { target: { value: "0002-06-30" } });
    fireEvent.change(asOf, { target: { value: "0202-06-30" } });
    expect(apiMock.GET.mock.calls.some(([, init]) => (init?.params?.query as { as_of?: string } | undefined)?.as_of)).toBe(false);
    fireEvent.change(asOf, { target: { value: "2026-06-30" } });
    await waitFor(() => expect(lastQuery()).toEqual({ group_by: "account", as_of: "2026-06-30" }));
  });
});


describe("Investments, a column set saved in this browser (#1347)", () => {
  it("draws the saved set, reads the period for its period column and picks holdings as custom", async () => {
    window.localStorage.setItem(COLUMN_SETS_KEY, JSON.stringify([{ id: "set-1", name: "Income", columns: ["value", "paid_out"] }]));
    window.localStorage.setItem(HOLDINGS_VIEW_KEY, JSON.stringify({ columns: "set-1" }));
    routes();
    renderWithProviders(<Investments />, { route: "/investments" });
    expect(await screen.findByRole("columnheader", { name: "Paid out" })).toBeInTheDocument();
    expect(within(screen.getByRole("group", { name: "Columns" })).getByRole("button", { name: "Simple" }))
      .toHaveAttribute("aria-pressed", "false");
    // The saved set is chosen from the menu beside the built-ins.
    expect(screen.getByRole("button", { name: "Income" })).toBeInTheDocument();
    await waitFor(() => expect(lastQuery()).toEqual({ group_by: "account", period: "1y" }));
    expect(pickedItem(screen.getByRole("link", { name: "TRUSTX" }).closest<HTMLElement>("[data-agent-pickable]")!)?.anchor)
      .toEqual({ kind: "holding", symbol: "TRUSTX", account_id: "a-1", period: "1y", columns: "custom" });
  });
});

describe("Ask your agent on the Holdings tab (#1341 2c)", () => {
  const anchorAt = (node: Element) => pickedItem(node.closest<HTMLElement>("[data-agent-pickable]")!)?.anchor;

  it("makes each account's holding, its lots and its shares in no lot a pick with the view", async () => {
    routes();
    const { user } = renderWithProviders(<Investments />, { route: "/investments" });
    expect(anchorAt(await screen.findByRole("link", { name: "TRUSTX" })))
      .toEqual({ kind: "holding", symbol: "TRUSTX", account_id: "a-1", columns: "simple" });
    await user.click(await screen.findByRole("button", { name: "Show or hide EXCO's 2 lots" }));
    expect(anchorAt(await screen.findByText("Mar 1, 2023")))
      .toEqual({ kind: "lot", account_id: "a-2", symbol: "EXCO", lot_id: "lot-1" });
    expect(anchorAt(screen.getByText("Not in a lot"))).toEqual({ kind: "lot", account_id: "a-2", symbol: "EXCO" });
    // The Performance columns send their period and benchmark.
    await user.click(within(screen.getByRole("group", { name: "Columns" })).getByRole("button", { name: "Performance" }));
    await waitFor(() => expect(anchorAt(screen.getByRole("link", { name: "TRUSTX" })))
      .toEqual({ kind: "holding", symbol: "TRUSTX", account_id: "a-1", period: "1y", columns: "performance" }));
  });

  it("picks a holding across the accounts, each account's part, and one under a tax type", async () => {
    routes();
    const { user } = renderWithProviders(<Investments />, { route: "/investments" });
    await user.click(await screen.findByRole("button", { name: "Holding" }));
    const acme = await screen.findByRole("button", { name: "Show or hide ACME's 2 accounts" });
    expect(anchorAt(acme)).toEqual({ kind: "holding", symbol: "ACME", columns: "simple" });
    await user.click(acme);
    expect(anchorAt(screen.getByRole("link", { name: "Example IRA" })))
      .toEqual({ kind: "holding", symbol: "ACME", account_id: "a-3", columns: "simple" });
    routes({ acrossAccounts: { ...acrossAccounts, group_by: "tax_treatment", sections: [{ ...acrossAccounts.sections[0], key: "tax_deferred" }] } });
    await user.click(screen.getByRole("button", { name: "Tax type" }));
    await waitFor(() => expect(anchorAt(screen.getByRole("button", { name: "Show or hide ACME's 2 accounts" })))
      .toEqual({ kind: "holding", symbol: "ACME", tax_treatment: "tax_deferred", columns: "simple" }));
  });

  it("sends the scope's group and the as-of day with a holding", async () => {
    routes({ byAccount: { ...byAccount, groups: ["brokerage", "retirement"] } });
    window.localStorage.setItem(HOLDINGS_VIEW_KEY, JSON.stringify({ scope: "retirement" }));
    renderWithProviders(<Investments />, { route: "/investments" });
    const field = await screen.findByLabelText("As of");
    fireEvent.change(field, { target: { value: "2026-06-30" } });
    fireEvent.blur(field);
    await waitFor(() => expect(anchorAt(screen.getByRole("link", { name: "TRUSTX" })))
      .toEqual({ kind: "holding", symbol: "TRUSTX", account_id: "a-1", as_of: "2026-06-30", columns: "simple" }));
  });

  it("keeps the scope's group with a tax type when grouped by tax type", async () => {
    routes({
      byAccount: { ...byAccount, groups: ["brokerage", "retirement"] },
      acrossAccounts: { ...acrossAccounts, group_by: "tax_treatment", groups: ["brokerage", "retirement"],
        sections: [{ ...acrossAccounts.sections[0], key: "tax_deferred" }] },
    });
    window.localStorage.setItem(HOLDINGS_VIEW_KEY, JSON.stringify({ scope: "retirement", groupBy: "tax_treatment" }));
    renderWithProviders(<Investments />, { route: "/investments" });
    expect(anchorAt(await screen.findByRole("button", { name: "Show or hide ACME's 2 accounts" }))).toEqual({
      kind: "holding", symbol: "ACME", group: "retirement", tax_treatment: "tax_deferred", columns: "simple",
    });
  });
});
