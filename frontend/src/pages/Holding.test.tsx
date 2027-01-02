import { fireEvent, screen, within } from "@testing-library/react";
import { Route, Routes } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import { AccountHoldings } from "../components/HoldingsTable";
import { apiMock, fail, mockApi, ok, type CallInit } from "../test/api";
import { holdingPerformanceOut, performanceOut, priceStatusOut } from "../test/fixtures";
import { renderWithProviders } from "../test/render";
import { focusTip } from "../test/tooltip";
import Holding from "./Holding";
import Investments from "./Investments";
import { pickedItem } from "../agent-ui/Pickable";
import { AgentProvider } from "../agent-ui/AgentProvider";
import { createMockAgentUi } from "../agent-ui/testClient";

const account = {
  id: "broker", name: "Example Brokerage", type: "brokerage", currency: "USD", holdings_source: "manual",
};
const position = {
  id: "pos", symbol: "XLOT", name: "Example Fund", closed_at: null, quantity: "8", price: "20",
  price_as_of: "2025-02-28", market_value: "160", cost_basis: "80", unrealized_gain: "80", gain_pct: "100",
};
const lot = {
  id: "lot", acquired_on: "2024-02-29", acquisition: "rsu_vest", plan: "Example plan", term: "short",
  long_on: "2025-03-01", remaining: "8", opened_quantity: "10", market_value: "160",
  current_basis_per_share: "10", remaining_basis: "80", unrealized_gain: "80", gain_pct: "100",
};
const summary = {
  account_id: account.id, name: account.name, currency: "USD", source: "manual", as_of: "2025-02-28",
  investment_kind: "brokerage", investment_group: "brokerage", tax_treatment: "taxable",
  lines: [{
    symbol: position.symbol, name: position.name, open_lots: 1, source: "manual", position_id: "pos",
    market_value: "160", quantity: "8", price: "20", unrealized_gain: "80", gain_pct: "100", weight_pct: "100",
  }],
  market_value: "160", cash: "0", total: "160", unvested: [],
};
const award = {
  symbol: "XLOT", units: "65", value: "1300", price: "20", price_as_of: "2025-02-28",
  next_vest_date: "2025-03-02", next_vest_units: "20", next_vest_value: "400", complete: true,
};
const clock = { "GET /clock": ok({ ledger_today: "2025-02-28", timezone: "UTC" }) };
const route = "/accounts/broker/holdings/XLOT";
const emptyGains = { sales: 0 };
const holdingRoutes = (ui = <Holding />) => (
  <Routes>
    <Route path="/investments" element={ui} />
    <Route path="/accounts/:accountId" element={ui} />
    <Route path="/accounts/:accountId/holdings/:symbol" element={<Holding />} />
  </Routes>
);
const lots = {
  lots: [lot], position, unallocated_value: "0",
  summary: { open_lots: 1, unallocated_quantity: "0", capture: null },
  total: 1, next_cursor: null,
};

function detailMocks() {
  return {
    ...clock,
    "GET /accounts/{account_id}": ok(account),
    "GET /accounts/{account_id}/positions": ok([position]),
    "GET /positions/{position_id}/lots": ok(lots),
    "GET /accounts/{account_id}/holdings/summary": ok(summary),
    "GET /accounts/{account_id}/realized-gains": ok(emptyGains),
    "GET /holdings/portfolio": portfolioRoute([summary]),
    "GET /investments/performance": ok(holdingPerformanceOut()),
    "GET /prices/status": ok(priceStatusOut()),
  };
}

type Account = { account_id: string; lines: ({ symbol: string } & Record<string, unknown>)[] } & Record<string, unknown>;

/** GET /holdings/portfolio's answer for these accounts, grouped as asked. */
function portfolio(accounts: Account[], groupBy: unknown = "account") {
  const symbols = [...new Set(accounts.flatMap((a) => a.lines.map((line) => line.symbol)))];
  return {
    totals: [], stale_price: 0, no_price: 0, accounts, groups: ["brokerage"], group_by: groupBy ?? "account",
    sections: groupBy === "holding"
      ? [{
        key: "all", account_ids: accounts.map((a) => a.account_id), currency: "USD", total: "0", unrealized_gain: null,
        holdings: symbols.map((symbol) => ({
          symbol, currency: "USD", name: null, kind: "security", quantity: "1", price: null, market_value: null,
          cost_basis: null, unrealized_gain: null, gain_pct: null, weight_pct: null, short_term_gain: null,
          long_term_gain: null, manual_price: false, stale_price: false, no_price: false, unpriceable: false,
          value_out_of_range: false,
          account_ids: accounts.filter((a) => a.lines.some((line) => line.symbol === symbol)).map((a) => a.account_id),
          parts: [],
        })),
      }]
      : [{
        key: "brokerage", account_ids: accounts.map((a) => a.account_id), currency: "USD", total: "0",
        unrealized_gain: null, holdings: [],
      }],
  };
}

const portfolioRoute = (accounts: Account[]) => (init: CallInit) =>
  ok(portfolio(accounts, init.params?.query?.group_by));

function stubModal() {
  // jsdom has the dialog element, with no top-layer methods.
  const prototype = HTMLDialogElement.prototype;
  Object.defineProperties(prototype, {
    showModal: { configurable: true, value(this: HTMLDialogElement) { this.open = true; } },
    close: { configurable: true, value(this: HTMLDialogElement) { this.open = false; } },
  });
  return () => {
    Reflect.deleteProperty(prototype, "showModal");
    Reflect.deleteProperty(prototype, "close");
  };
}

/** The Investments page's other reads: the value hero's (#1344). */
const investmentsMocks = {
  "GET /investments/performance": ok(performanceOut()),
};

describe("holding links", () => {
  it("links every holding, hand-tracked or from the feed (#1343)", async () => {
    mockApi({
      ...detailMocks(),
      ...investmentsMocks,
      "GET /holdings/portfolio": portfolioRoute([
        summary,
        { ...summary, account_id: "feed", name: "Example Feed", source: "feed",
          lines: [{ ...summary.lines[0], symbol: "XFED", source: "feed", open_lots: null }] },
      ]),
    });
    const { user } = renderWithProviders(holdingRoutes(<Investments />), { route: "/investments" });
    expect(await screen.findByText(/1 lot/)).toBeVisible();
    expect(screen.getByRole("link", { name: "XFED" })).toHaveAttribute("href", "/accounts/feed/holdings/XFED");
    await user.click(screen.getByRole("link", { name: "XLOT" }));
    expect(await screen.findByRole("region", { name: "Lots" })).toBeVisible();
    expect(await screen.findByRole("table", { name: "Lots" })).toBeVisible();
    expect(screen.queryByRole("region", { name: "Vesting" })).toBeNull();
    expect(apiMock.GET.mock.calls.some(([path]) => path === "/accounts/{account_id}/awards")).toBe(false);
  });

  it.each(["investments", "account"])("links an award with no owned shares from %s", async (entry) => {
    const onlyAward = { ...summary, lines: [], market_value: "0", total: "0", unvested: [award] };
    mockApi({
      ...detailMocks(),
      "GET /accounts/{account_id}/positions": ok([]),
      "GET /accounts/{account_id}/holdings/summary": ok(onlyAward),
      "GET /holdings/portfolio": portfolioRoute([onlyAward]),
      ...investmentsMocks,
      "GET /accounts/{account_id}/awards": ok({
        unvested: [award], awards: [activeAward], capture: null,
      }),
    });
    const isPortfolio = entry === "investments";
    const view = renderWithProviders(holdingRoutes(isPortfolio ? <Investments /> : (
      <AccountHoldings accountId={account.id} view={{ period: "1y", start: "", end: "", custom: false, benchmarks: null }}
        onChange={() => undefined} />
    )), { route: isPortfolio ? "/investments" : "/accounts/broker" });
    const link = await screen.findByRole("link", { name: "Vesting schedule" });
    expect(link).toHaveAttribute("href", `${route}#vesting`);
    await view.user.click(link);
    expect(await screen.findByRole("region", { name: "Vesting" })).toBeVisible();
    expect(screen.getByRole("region", { name: "Lots" })).toHaveTextContent("0 open lots");
  });
});

describe("lots and vesting", () => {
  it("shows an unallocated row and requests closed lots from the same holding", async () => {
    mockApi({
      ...detailMocks(),
      "GET /positions/{position_id}/lots": (init) => ok({
        ...lots,
        lots: init.params?.query?.show_closed ? [{ ...lot, acquired_on: "2022-06-02" }, lot] : [lot],
        position: { ...position, cost_basis: null, unrealized_gain: null, gain_pct: null },
        unallocated_value: "40",
        summary: { ...lots.summary, unallocated_quantity: "2" },
      }),
    });
    const { user } = renderWithProviders(holdingRoutes(), { route });
    const unallocated = await screen.findByRole("rowheader", { name: "Not in a lot" });
    expect(unallocated.parentElement).toHaveTextContent("$40.00");
    expect(within(screen.getByRole("region", { name: "XLOT totals" })).getAllByText("—")).toHaveLength(2);
    expect(screen.getByText("long Mar 1, 2025")).toBeVisible();
    expect(screen.getByRole("link", { name: "Edit positions" })).toHaveAttribute("href", "/accounts/broker?tab=positions");
    await user.click(screen.getByLabelText("Show closed lots"));
    expect(await screen.findByRole("button", { name: "Jun 2, 2022" })).toBeVisible();
  });

  it("shows the vested opening, allocated sale and register link, and restores focus on close", async () => {
    const restoreModal = stubModal();
    mockApi({
      ...detailMocks(),
      "GET /lots/{lot_id}": ok({
        ...lot, cost_basis: "100", external_ref: null, external_ref_withheld: true,
        opening: { kind: "vest", occurred_on: "2024-02-29", quantity: "10", price: "10" },
        vest: { date: "2024-02-29", gross: "15", withheld: "5", delivered: "10", price: "10" },
        disposition_rows: [
          { id: "sale", live: true, event_kind: "sell", disposed_on: "2025-02-27", quantity: "2",
            method: "specific", price: "25", cost_basis: "20", proceeds: "50", realized_gain: "30",
            term: "short", transaction_id: "cash-row" },
          { id: "undone", live: false, event_kind: "sell", disposed_on: "2025-02-25", quantity: "5" },
        ],
      }),
      "GET /accounts/{account_id}/realized-gains": ok({
        sales: 1, year: 2025, last_sale_on: "2025-02-27",
        long_sales: { gain: "0", incomplete: false }, short_sales: { gain: "30", incomplete: false },
      }),
    });
    try {
      const { user } = renderWithProviders(holdingRoutes(), { route });
      const trigger = await screen.findByRole("button", { name: "Feb 29, 2024" });
      await user.click(trigger);
      const dialog = await screen.findByRole("dialog", { name: "Lot acquired Feb 29, 2024" });
      expect(within(dialog).getByText("15 units")).toBeVisible();
      expect(within(dialog).getByText("5 shares")).toBeVisible();
      expect(within(dialog).getByText("10 shares")).toBeVisible();
      expect(within(dialog).getByText("Price at vest (fair market value)").parentElement).toHaveTextContent("$10.00");
      expect(within(dialog).getByText("+10 shares at $10.00 · basis $100.00")).toBeVisible();
      expect(within(dialog).getByText(/Proceeds \$50.00/)).toHaveTextContent("basis $20.00 · gain +$30.00, short-term");
      expect(within(dialog).getByRole("link", { name: "Open the sale in the register" })).toHaveAttribute(
        "href", "/accounts/broker?transaction=cash-row",
      );
      expect(within(dialog).queryByText(/Sold 5 shares/)).toBeNull();
      await user.click(within(dialog).getByRole("button", { name: "Close" }));
      expect(trigger).toHaveFocus();
      expect(screen.getByText(/From 1 sale/)).toBeVisible();
    } finally {
      restoreModal();
    }
  });

  it.each([
    { price: null, displayedPrice: "—", history: "+10 shares · basis $100.00" },
    { price: "9", displayedPrice: "$9.00", history: "+10 shares at $9.00 · basis $100.00" },
  ])("shows only the recorded opening price ($price) in lot history", async ({ price, displayedPrice, history }) => {
    const restoreModal = stubModal();
    mockApi({
      ...detailMocks(),
      "GET /lots/{lot_id}": ok({
        ...lot, acquisition: "buy", plan: null, basis_per_share: "10", cost_basis: "100",
        opening: { kind: "buy", occurred_on: lot.acquired_on, quantity: "10", price, fees: "10" },
        vest: null, disposition_rows: [],
      }),
    });
    const { user, unmount } = renderWithProviders(holdingRoutes(), { route });
    try {
      await user.click(await screen.findByRole("button", { name: "Feb 29, 2024" }));
      const dialog = within(await screen.findByRole("dialog", { name: "Lot acquired Feb 29, 2024" }));
      const opening = within(dialog.getByRole("region", { name: "How it opened" }));
      expect(opening.getByText("Price").parentElement).toHaveTextContent(`Price${displayedPrice}`);
      expect(within(dialog.getByRole("region", { name: "History" })).getByText(history)).toBeVisible();
    } finally {
      unmount();
      restoreModal();
    }
  });

  it("marks the next, due, recorded and forfeited vests, and folds a fully vested award", async () => {
    mockApi({
      ...detailMocks(),
      "GET /accounts/{account_id}/holdings/summary": ok({ ...summary, unvested: [award] }),
      "GET /accounts/{account_id}/awards": ok({
        unvested: [award], capture: null,
        awards: [activeAward, {
          ...activeAward, id: "done", plan: "Completed award", vested_quantity: "15", granted_quantity: "15",
          unvested_quantity: "0", next_vest_date: null, vests: [activeAward.vests[0]],
        }],
      }),
    });
    const { user } = renderWithProviders(holdingRoutes(), { route });
    const schedule = await screen.findByRole("table", { name: "Example plan vest schedule" });
    const row = (day: string) => within(schedule).getByRole("rowheader", { name: day }).parentElement!;
    expect(row("Feb 28, 2025")).toHaveTextContent("Due, not recorded");
    expect(row("Mar 2, 2025")).toHaveTextContent("Next · in 2 days");
    expect(within(row("May 2, 2025")).getAllByRole("cell")[1]).toBeEmptyDOMElement();
    expect(row("Apr 2, 2025")).toHaveTextContent("Forfeited");
    expect(row("Feb 29, 2024")).toHaveTextContent("15Vested");
    expect(within(row("Feb 29, 2024")).getByRole("button")).toHaveTextContent("Feb 29, 2024");
    expect(screen.queryByRole("table", { name: "Completed award vest schedule" })).toBeNull();
    await user.click(screen.getByRole("button", { name: "Show schedule" }));
    expect(screen.getByRole("table", { name: "Completed award vest schedule" })).toBeVisible();
  });

  it("shows only the folded line for a fully vested award with no vest rows", async () => {
    const fullyVested = {
      ...award, units: "0", value: "0", next_vest_date: null, next_vest_units: null, next_vest_value: null,
    };
    mockApi({
      ...detailMocks(),
      "GET /accounts/{account_id}/holdings/summary": ok({ ...summary, unvested: [fullyVested] }),
      "GET /accounts/{account_id}/awards": ok({
        unvested: [fullyVested], capture: { as_of: "2025-02-28" },
        awards: [{
          ...activeAward, vested_quantity: "100", unvested_quantity: "0", next_vest_date: null,
          reported_vested_quantity: "100", reported_as_of: "2025-02-28", vests: [],
        }],
      }),
    });
    renderWithProviders(holdingRoutes(), { route });
    const vesting = within(await screen.findByRole("region", { name: "Vesting" }));
    expect(vesting.getByText("Granted Feb 20, 2024 · 100 units · fully vested")).toBeVisible();
    expect(vesting.queryByRole("button", { name: "Show schedule" })).toBeNull();
    expect(vesting.queryByRole("table")).toBeNull();
  });
});

const activeAward = {
  id: "active", plan: "Example plan", granted_on: "2024-02-20", granted_quantity: "100", vested_quantity: "15",
  unvested_known: true, unvested_quantity: "65", next_vest_date: "2025-03-02",
  vests: [
    { id: "vested", vest_date: "2024-02-29", status: "vested", quantity: "20", lot_id: "lot",
      vested_gross: "15", vested_withheld: "5", vested_net: "10", vested_fmv: "10" },
    { id: "due", vest_date: "2025-02-28", status: "scheduled", quantity: "20" },
    { id: "next", vest_date: "2025-03-02", status: "scheduled", quantity: "20" },
    { id: "forfeited", vest_date: "2025-04-02", status: "forfeited", quantity: "20" },
    { id: "future", vest_date: "2025-05-02", status: "scheduled", quantity: "20" },
  ],
};

/** A holding from a bank feed (#1343). */
const feedAccount = { ...account, id: "feed", name: "Example Feed", holdings_source: "feed", feed_provider: "plaid" };
const feedLine = {
  ...summary.lines[0], symbol: "XLOT", source: "feed", position_id: null, open_lots: null, quantity: "3",
  market_value: "60", cost_basis: "45", unrealized_gain: "15", gain_pct: "33.33", price: "20",
  price_as_of: "2025-02-27",
};
const feedSummary = { ...summary, account_id: "feed", name: "Example Feed", source: "feed", lines: [feedLine] };

describe("feed holdings and names (#1343)", () => {

  it("shows a feed account's holding with its figures and the other accounts holding it", async () => {
    mockApi({
      ...clock,
      "GET /accounts/{account_id}": ok(feedAccount),
      "GET /accounts/{account_id}/positions": ok([]),
      "GET /accounts/{account_id}/holdings/summary": ok(feedSummary),
      "GET /holdings/portfolio": (init) => ok(portfolio(
        init.params?.query?.account === "feed" ? [feedSummary] : [feedSummary, summary],
        init.params?.query?.group_by,
      )),
      "GET /investments/performance": ok(holdingPerformanceOut()),
      "GET /prices/status": ok(priceStatusOut()),
    });
    renderWithProviders(holdingRoutes(), { route: "/accounts/feed/holdings/XLOT" });
    const totals = within(await screen.findByRole("region", { name: "XLOT totals" }));
    expect(totals.getByText("3")).toBeVisible();
    expect(totals.getByText("$45.00")).toBeVisible();
    expect(totals.getByText("+$15.00")).toBeVisible();
    expect(screen.getByText(/Example Feed · from Plaid · \$20.00 as of Feb 27, 2025/)).toBeVisible();
    expect(await screen.findByRole("link", { name: "Example Brokerage" })).toHaveAttribute(
      "href", "/accounts/broker/holdings/XLOT",
    );
    expect(apiMock.GET).toHaveBeenCalledWith("/holdings/portfolio", { params: { query: { group_by: "holding" } } });
    expect(screen.getByRole("region", { name: "Lots" })).toHaveTextContent("No lots yet.");
    expect(screen.queryByText(/takes its holdings from a feed/)).toBeNull();
  });

  it("renames an award in place and says who named it", async () => {
    mockApi({
      ...detailMocks(),
      "GET /accounts/{account_id}/holdings/summary": ok({ ...summary, unvested: [award] }),
      "GET /accounts/{account_id}/awards": ok({
        unvested: [award], capture: null,
        awards: [{ ...activeAward, plan_source: "capture", created_at: "2024-02-21T15:00:00Z" }],
      }),
      "PATCH /awards/{award_id}": ok({}),
    });
    const { user } = renderWithProviders(holdingRoutes(), { route });
    const vesting = within(await screen.findByRole("region", { name: "Vesting" }));
    expect(vesting.getByText("named by the capture of Feb 21, 2024")).toBeVisible();
    await user.click(vesting.getByRole("button", { name: "Rename award" }));
    const field = vesting.getByRole("textbox", { name: "Name of the award" });
    expect(field).toHaveValue("Example plan");
    await user.clear(field);
    await user.type(field, "Signing grant");
    await user.click(vesting.getByRole("button", { name: "Save" }));
    expect(apiMock.PATCH).toHaveBeenCalledWith("/awards/{award_id}", {
      params: { path: { award_id: "active" } }, body: { plan: "Signing grant" },
    });
  });

  it("renames a lot from its drawer; a blank name clears it", async () => {
    const restoreModal = stubModal();
    mockApi({
      ...detailMocks(),
      "GET /lots/{lot_id}": ok({
        ...lot, acquisition: "buy", plan_source: "capture", plan_named_on: null, status: "open",
        opening: null, vest: null, disposition_rows: [],
      }),
      "PATCH /lots/{lot_id}": ok({}),
    });
    const { user, unmount } = renderWithProviders(holdingRoutes(), { route });
    try {
      await user.click(await screen.findByRole("button", { name: "Feb 29, 2024" }));
      const dialog = within(await screen.findByRole("dialog", { name: "Lot acquired Feb 29, 2024" }));
      // A lot a buy recorded with a label has no capture to date it by.
      expect(dialog.getByText("named when it was recorded")).toBeVisible();
      await user.click(dialog.getByRole("button", { name: "Rename lot" }));
      await user.clear(dialog.getByRole("textbox", { name: "Name of the lot" }));
      await user.click(dialog.getByRole("button", { name: "Save" }));
      expect(apiMock.PATCH).toHaveBeenCalledWith("/lots/{lot_id}", {
        params: { path: { lot_id: "lot" } }, body: { plan: null },
      });
    } finally {
      unmount();
      restoreModal();
    }
  });
});

describe("the holding's Performance card and lot returns (#1344)", () => {
  const perfCalls = () => apiMock.GET.mock.calls.filter(([path]) => path === "/investments/performance")
    .map(([, init]) => (init as CallInit).params?.query);
  const lotCalls = () => apiMock.GET.mock.calls.filter(([path]) => path === "/positions/{position_id}/lots")
    .map(([, init]) => (init as CallInit).params?.query);

  it("never offers Your target mix: it compares a whole scope, not a holding (#1347)", async () => {
    mockApi({ ...detailMocks(), "GET /investments/performance": ok(holdingPerformanceOut()) });
    const { user } = renderWithProviders(holdingRoutes(), { route });
    const card = await screen.findByRole("region", { name: "Performance" });
    await within(card).findByRole("region", { name: "Summary" });
    await user.click(within(card).getByRole("button", { name: "Add" }));
    expect(await screen.findByRole("menuitem", { name: "Total US market (VTI)" })).toBeInTheDocument();
    expect(screen.queryByRole("menuitem", { name: "Your target mix" })).not.toBeInTheDocument();
  });

  it("shows the security's return, the benchmark, the gain on it and since first held, all the server's", async () => {
    mockApi({
      ...detailMocks(),
      "GET /investments/performance": (init) => ok(init.params?.query?.period === "all"
        ? holdingPerformanceOut({ period: { start: "2023-05-02", end: "2025-02-28", opening_date: "2023-05-01", yearly: true } })
        : holdingPerformanceOut()),
    });
    renderWithProviders(holdingRoutes(), { route });
    const card = await screen.findByRole("region", { name: "Performance" });
    const summary = await within(card).findByRole("region", { name: "Summary" });
    expect(summary).toHaveTextContent("XLOT, past year12.5%price and dividends together");
    // The security against the benchmark's own total return.
    expect(summary).toHaveTextContent("S&P 500 (SPY)10.1%2.4 points ahead");
    expect(summary).toHaveTextContent("Your gain on it+$48.00after $300.00 you put in");
    // One short line: the day it was first held.
    expect(await within(summary).findByText("May 1, 2023")).toBeInTheDocument();
    expect(summary).toHaveTextContent("Since you first held it11.8%May 1, 2023");
    expect(summary).not.toHaveTextContent("same deposits");
    expect(perfCalls()).toContainEqual({ account: "broker", symbol: "XLOT", period: "1y", chart: true });
    expect(perfCalls()).toContainEqual({ account: "broker", symbol: "XLOT", period: "all" });
    // Growth % opens: the security's own growth beside the benchmark's.
    expect(within(card).getByRole("img", { name: "Growth of XLOT and the benchmarks" })).toBeInTheDocument();
    expect(card).toHaveTextContent("XLOT +12.5%");
    expect(card).toHaveTextContent("S&P 500 (SPY) +9.4%");
    expect(card).toHaveTextContent("Bought or sold");
    // The day its share count changed: its ring, and what was bought in its day card.
    const chart = within(card).getByRole("img", { name: "Growth of XLOT and the benchmarks" });
    fireEvent.keyDown(chart, { key: "Home" });
    fireEvent.keyDown(chart, { key: "ArrowRight" });
    const day = screen.getByTestId("chart-day-card");
    expect(day).toHaveTextContent("Jun 2, 2024");
    expect(day).toHaveTextContent("XLOT+7.1%");
    expect(day).toHaveTextContent("Bought $300.00 on Jun 2, 2024");
    expect(day).not.toHaveTextContent("Bought or sold");
  });

  it("says a holding was not held in the period, not the server's refusal", async () => {
    mockApi({
      ...detailMocks(),
      "GET /investments/performance": fail(422, { code: "not_held", message: "XLOT is not held in this scope over the period" }),
    });
    renderWithProviders(holdingRoutes(), { route });
    const card = await screen.findByRole("region", { name: "Performance" });
    expect(await within(card).findByText("Not held in this period.")).toBeInTheDocument();
    expect(card).not.toHaveTextContent("not held in this scope");
  });

  it("shows any other refusal as itself", async () => {
    mockApi({
      ...detailMocks(),
      "GET /investments/performance": fail(422, "at most 2 benchmarks"),
    });
    renderWithProviders(holdingRoutes(), { route });
    const card = await screen.findByRole("region", { name: "Performance" });
    expect(await within(card).findByText(/at most 2 benchmarks/)).toBeInTheDocument();
    expect(card).not.toHaveTextContent("Not held in this period.");
  });

  it("says why the card could not load", async () => {
    mockApi({
      ...detailMocks(),
      "GET /investments/performance": fail(500, "the database is unavailable"),
    });
    renderWithProviders(holdingRoutes(), { route });
    const card = await screen.findByRole("region", { name: "Performance" });
    expect(await within(card).findByText(/the database is unavailable/)).toBeInTheDocument();
  });

  it("shows the dividends paid on a holding entered in Purser without the bank's note", async () => {
    mockApi({ ...detailMocks(), "GET /investments/performance": ok(holdingPerformanceOut()) });
    renderWithProviders(holdingRoutes(), { route });
    const tiles = await screen.findByRole("region", { name: "Summary" });
    const tip = await focusTip(within(tiles).getByText("+$48.00"));
    expect(tip).toHaveTextContent("Dividends paid$6.00");
    expect(tip).not.toHaveTextContent("your bank's prices");
  });

  it("tells a feed holding's dividends paid carry the bank's prices", async () => {
    mockApi({
      ...clock,
      "GET /accounts/{account_id}": ok(feedAccount),
      "GET /accounts/{account_id}/positions": ok([]),
      "GET /accounts/{account_id}/holdings/summary": ok(feedSummary),
      "GET /holdings/portfolio": (init) => ok(portfolio(
        init.params?.query?.account === "feed" ? [feedSummary] : [feedSummary, summary],
        init.params?.query?.group_by,
      )),
      "GET /investments/performance": ok(holdingPerformanceOut()),
      "GET /prices/status": ok(priceStatusOut()),
    });
    renderWithProviders(holdingRoutes(), { route: "/accounts/feed/holdings/XLOT" });
    const tiles = await screen.findByRole("region", { name: "Summary" });
    const tip = await focusTip(within(tiles).getByText("+$48.00"));
    expect(tip).toHaveTextContent("Dividends paid$6.00");
    expect(tip).toHaveTextContent("Includes differences between your bank's prices and market closes.");
  });

  it("switches to Price and My value", async () => {
    mockApi(detailMocks());
    const { user } = renderWithProviders(holdingRoutes(), { route });
    const card = await screen.findByRole("region", { name: "Performance" });
    await user.click(within(card).getByRole("button", { name: "Price" }));
    expect(within(card).getByRole("img", { name: "XLOT's price over the period" })).toBeInTheDocument();
    expect(card).toHaveTextContent("XLOT price");
    expect(card).not.toHaveTextContent("S&P 500 (SPY) +9.4%");
    await user.click(within(card).getByRole("button", { name: "My value" }));
    expect(within(card).getByRole("img", { name: "The value of your XLOT over the period" })).toBeInTheDocument();
  });

  it("adds Total return and the benchmark to each lot, and follows the chosen benchmark", async () => {
    mockApi({
      ...detailMocks(),
      "GET /positions/{position_id}/lots": (init) => ok({
        ...lots,
        benchmark: init.params?.query?.benchmark === "none" ? null : "SPY",
        lots: [{
          ...lot,
          total_return: { value: "25.50", basis: "yearly" },
          benchmark_return: init.params?.query?.benchmark === "none" ? null : { value: "14.10", basis: "yearly" },
        }],
      }),
    });
    const { user } = renderWithProviders(holdingRoutes(), { route });
    const table = await screen.findByRole("table", { name: "Lots" });
    expect(within(table).getByRole("columnheader", { name: "Unrealized gain" })).toBeInTheDocument();
    expect(within(table).getByRole("columnheader", { name: "S&P 500 (SPY)" })).toBeInTheDocument();
    expect(await within(table).findByText("25.5%/yr")).toBeInTheDocument();
    expect(within(table).getByText("14.1%/yr")).toBeInTheDocument();
    expect(lotCalls()[0]).toEqual({ cursor: undefined, show_closed: false, returns: true });
    await user.click(screen.getByRole("button", { name: "Stop comparing with SPY" }));
    await vi.waitFor(() => expect(lotCalls().at(-1)).toEqual({ cursor: undefined, show_closed: false, returns: true, benchmark: "none" }));
    expect(perfCalls().at(-1)).toMatchObject({ benchmark: ["none"] });
    expect(await within(table).findByRole("columnheader", { name: "Benchmark" })).toBeInTheDocument();
  });
});

describe("Ask your agent on the holding page (#1344 E)", () => {
  const anchorAt = (node: Element) => {
    const element = node.closest<HTMLElement>("[data-agent-pickable]");
    return element ? pickedItem(element)?.anchor : undefined;
  };

  it("makes each tile a figure of the holding, the chart a pick with its mode, and each lot's returns", async () => {
    mockApi({
      ...detailMocks(),
      "GET /positions/{position_id}/lots": ok({
        ...lots, benchmark: "SPY",
        lots: [{ ...lot, total_return: { value: "25.50", basis: "yearly" }, benchmark_return: { value: "14.10", basis: "yearly" } }],
      }),
    });
    const { user } = renderWithProviders(holdingRoutes(), { route });
    const card = await screen.findByRole("region", { name: "Performance" });
    const summary = await within(card).findByRole("region", { name: "Summary" });
    const holding = { account_id: "broker", symbol: "XLOT", period: "1y" };
    expect(anchorAt(within(summary).getByText("XLOT, past year"))).toEqual({ kind: "figure", figure: "investment_return", ...holding });
    expect(anchorAt(within(summary).getByText("S&P 500 (SPY)"))).toEqual({ kind: "figure", figure: "benchmark_return", ...holding });
    expect(anchorAt(within(summary).getByText("Your gain on it"))).toEqual({ kind: "figure", figure: "gain_on_holding", ...holding });
    expect(anchorAt(within(summary).getByText("Since you first held it")))
      .toEqual({ kind: "figure", figure: "your_return", ...holding, period: "all" });
    const chart = within(card).getByRole("img", { name: "Growth of XLOT and the benchmarks" });
    expect(anchorAt(chart)).toMatchObject({ kind: "chart", chart: "investment_performance", symbol: "XLOT", mode: "growth" });
    await user.click(within(card).getByRole("button", { name: "Price" }));
    expect(anchorAt(within(card).getByRole("img", { name: "XLOT's price over the period" }))).toMatchObject({ mode: "price" });

    const table = await screen.findByRole("table", { name: "Lots" });
    const lotFigure = { kind: "figure", lot_id: "lot", account_id: "broker", symbol: "XLOT", period: "all" };
    expect(anchorAt(await within(table).findByText("25.5%/yr"))).toEqual({ ...lotFigure, figure: "lot_return" });
    expect(anchorAt(within(table).getByText("14.1%/yr"))).toEqual({ ...lotFigure, figure: "benchmark_return" });
    // Removing the benchmark asks the lots about none.
    await user.click(screen.getByRole("button", { name: "Stop comparing with SPY" }));
    await vi.waitFor(() => expect(anchorAt(within(table).getByText("25.5%/yr"))).toMatchObject({ benchmark: [] }));
  });
});

describe("Ask your agent on holdings and lots (#1341 2c)", () => {
  const anchorAt = (node: Element) => {
    const element = node.closest<HTMLElement>("[data-agent-pickable]");
    return element ? pickedItem(element)?.anchor : undefined;
  };

  it("makes the header the holding, each lot row a lot, the shares in no lot and each vested lot picks", async () => {
    mockApi({
      ...detailMocks(),
      "GET /positions/{position_id}/lots": ok({
        ...lots, unallocated_value: "40", summary: { ...lots.summary, unallocated_quantity: "2" },
      }),
      "GET /accounts/{account_id}/holdings/summary": ok({ ...summary, unvested: [award] }),
      "GET /accounts/{account_id}/awards": ok({ unvested: [award], awards: [activeAward], capture: null }),
    });
    renderWithProviders(holdingRoutes(), { route });
    const totals = await screen.findByRole("region", { name: "XLOT totals" });
    expect(anchorAt(totals)).toEqual({ kind: "holding", symbol: "XLOT", account_id: "broker", columns: null });
    const table = await screen.findByRole("table", { name: "Lots" });
    // The whole row is the lot; its return cells stay figures.
    expect(anchorAt(await within(table).findByRole("button", { name: "Feb 29, 2024" })))
      .toEqual({ kind: "lot", account_id: "broker", symbol: "XLOT", lot_id: "lot" });
    expect(anchorAt(within(table).getByRole("rowheader", { name: "Not in a lot" })))
      .toEqual({ kind: "lot", account_id: "broker", symbol: "XLOT" });
    const vesting = await screen.findByRole("table", { name: "Example plan vest schedule" });
    const vested = within(vesting).getByRole("button", { name: "Feb 29, 2024" });
    expect(anchorAt(vested)).toEqual({ kind: "lot", account_id: "broker", symbol: "XLOT", lot_id: "lot" });
    // A vest with no lot yet is nothing to pick.
    expect(anchorAt(within(vesting).getByRole("rowheader", { name: "Mar 2, 2025" }))).toBeUndefined();
  });

  it("compares each lot row with the benchmark the card shows, none included", async () => {
    mockApi({
      ...detailMocks(),
      "GET /positions/{position_id}/lots": (init) => ok({ ...lots, benchmark: init.params?.query?.benchmark === "none" ? null : "SPY" }),
    });
    const { user } = renderWithProviders(holdingRoutes(), { route });
    const table = await screen.findByRole("table", { name: "Lots" });
    expect(anchorAt(await within(table).findByRole("button", { name: "Feb 29, 2024" })))
      .toEqual({ kind: "lot", account_id: "broker", symbol: "XLOT", lot_id: "lot" });
    await user.click(await screen.findByRole("button", { name: "Stop comparing with SPY" }));
    await vi.waitFor(() => expect(anchorAt(within(table).getByRole("button", { name: "Feb 29, 2024" })))
      .toEqual({ kind: "lot", account_id: "broker", symbol: "XLOT", lot_id: "lot", benchmark: [] }));
  });

  it.each([
    ["a sold-out holding", { "GET /accounts/{account_id}/positions": ok([{ ...position, closed_at: "2025-02-01T00:00:00Z" }]) }],
    ["an award with nothing owned", {
      "GET /accounts/{account_id}/positions": ok([]),
      "GET /accounts/{account_id}/holdings/summary": ok({ ...summary, lines: [], unvested: [award] }),
      "GET /accounts/{account_id}/awards": ok({ unvested: [award], awards: [activeAward], capture: null }),
    }],
  ])("leaves the header of %s unpicked: no holding is open to ask about", async (_case, routes) => {
    mockApi({ ...detailMocks(), ...routes });
    renderWithProviders(holdingRoutes(), { route });
    expect(anchorAt(await screen.findByRole("region", { name: "XLOT totals" }))).toBeUndefined();
  });

  it("makes each other account holding it a holding there", async () => {
    mockApi({
      ...clock,
      "GET /accounts/{account_id}": ok(feedAccount),
      "GET /accounts/{account_id}/positions": ok([]),
      "GET /accounts/{account_id}/holdings/summary": ok(feedSummary),
      "GET /holdings/portfolio": (init) => ok(portfolio(
        init.params?.query?.account === "feed" ? [feedSummary] : [feedSummary, summary],
        init.params?.query?.group_by,
      )),
      "GET /investments/performance": ok(holdingPerformanceOut()),
      "GET /prices/status": ok(priceStatusOut()),
    });
    renderWithProviders(holdingRoutes(), { route: "/accounts/feed/holdings/XLOT" });
    expect(anchorAt(await screen.findByRole("region", { name: "XLOT totals" })))
      .toEqual({ kind: "holding", symbol: "XLOT", account_id: "feed", columns: null });
    expect(anchorAt(await screen.findByRole("link", { name: "Example Brokerage" })))
      .toEqual({ kind: "holding", symbol: "XLOT", account_id: "broker", columns: null });
  });

  it("asks about a lot from its drawer: the drawer closes and the request opens at the lot", async () => {
    const restoreModal = stubModal();
    mockApi({
      ...detailMocks(),
      "GET /lots/{lot_id}": ok({ ...lot, cost_basis: "100", external_ref: null, external_ref_withheld: false,
        opening: null, vest: null, disposition_rows: [] }),
      "GET /agent-requests": ok([]),
      "GET /agent-requests/{id}": fail(404, "Request not found"),
    });
    vi.stubGlobal("ResizeObserver", class { observe() {} unobserve() {} disconnect() {} });
    const client = createMockAgentUi({ state: "connected" });
    const send = vi.spyOn(client, "send");
    try {
      const { user } = renderWithProviders(
        <AgentProvider isAdmin client={client}>{holdingRoutes()}</AgentProvider>,
        { route },
      );
      // The request compares with what the card shows: here, nothing.
      await user.click(await screen.findByRole("button", { name: "Stop comparing with SPY" }));
      await user.click(await screen.findByRole("button", { name: "Feb 29, 2024" }));
      const drawer = await screen.findByRole("dialog", { name: "Lot acquired Feb 29, 2024" });
      await user.click(await within(drawer).findByRole("button", { name: "Ask Agent" }));
      expect(screen.queryByRole("dialog", { name: "Lot acquired Feb 29, 2024" })).not.toBeInTheDocument();
      const composer = await screen.findByRole("dialog", { name: "Agent" });
      expect(within(composer).getByRole("region", { name: "About" })).toHaveTextContent("Lot · XLOT · Feb 29, 2024");
      expect(await within(composer).findByRole("list", { name: "Starting questions" }))
        .toHaveTextContent("When does this lot turn long-term?");
      await user.type(within(composer).getByRole("textbox", { name: "Your message" }), "Why?");
      await user.keyboard("{Control>}{Enter}{/Control}");
      await vi.waitFor(() => expect(send).toHaveBeenCalledOnce());
      expect(send.mock.calls[0][0].anchors).toEqual([
        { kind: "lot", account_id: "broker", symbol: "XLOT", lot_id: "lot", benchmark: [] },
      ]);
    } finally {
      vi.unstubAllGlobals();
      restoreModal();
    }
  });
});

/** Lots on an account whose holdings come from the feed (#1324). */
const feedPosition = {
  ...position, id: "fpos", count_source: "feed", cost_source: "lots", price_as_of: "2025-02-27",
};
const feedLots = {
  ...lots, position: feedPosition,
  summary: { ...lots.summary, position_id: "fpos", count_source: "feed", over_count: "0" },
};
const closedLot = {
  id: "closed-1", origin: "capture", capture_id: "cap", event_id: null, lot_id: null, live: true, voided: false,
  acquired_on: "2023-01-10", disposed_on: "2024-11-04", quantity: "4", cost_basis: "40", proceeds: "70",
  realized_gain: "30", term: "long", method: "specific", wash_sale_adjustment: "5", occurrence: 1,
};
const capture = { id: "cap", kind: "lots", as_of: "2024-12-01" };

function feedDetailMocks() {
  return {
    ...clock,
    "GET /accounts/{account_id}": ok(feedAccount),
    "GET /accounts/{account_id}/positions": ok([feedPosition]),
    "GET /positions/{position_id}/lots": ok(feedLots),
    "GET /accounts/{account_id}/holdings/summary": ok(feedSummary),
    "GET /accounts/{account_id}/realized-gains": ok(emptyGains),
    "GET /accounts/{account_id}/captures": ok([capture]),
    "GET /holdings/portfolio": portfolioRoute([feedSummary]),
    "GET /investments/performance": ok(holdingPerformanceOut()),
    "GET /prices/status": ok(priceStatusOut()),
  };
}
const feedRoute = "/accounts/feed/holdings/XLOT";

describe("lots on a feed account (#1324)", () => {
  it("shows the lots as on a hand-tracked account, from the feed's count, with the cost from the lots", async () => {
    mockApi(feedDetailMocks());
    renderWithProviders(holdingRoutes(), { route: feedRoute });
    const table = await screen.findByRole("table", { name: "Lots" });
    expect(within(table).getByRole("button", { name: "Feb 29, 2024" })).toBeVisible();
    expect(screen.getByText(/Example Feed · from Plaid · \$20.00 as of Feb 27, 2025/)).toBeVisible();
    expect(screen.queryByRole("link", { name: "Edit positions" })).toBeNull();
    const totals = within(screen.getByRole("region", { name: "XLOT totals" }));
    expect(totals.getByText("Cost basis").parentElement).toHaveTextContent("Cost basis$80.00from your lots");
    expect(screen.queryByText(/more shares than/)).toBeNull();
  });

  it("shows shares not in a lot and the feed's cost", async () => {
    mockApi({
      ...feedDetailMocks(),
      "GET /positions/{position_id}/lots": ok({
        ...feedLots, unallocated_value: "40",
        position: { ...feedPosition, quantity: "10", cost_basis: "95", cost_source: "feed" },
        lots_total: { quantity: "8", cost_basis: "80", market_value: "160", unrealized_gain: "80" },
        summary: { ...feedLots.summary, unallocated_quantity: "2" },
      }),
    });
    renderWithProviders(holdingRoutes(), { route: feedRoute });
    const unallocated = await screen.findByRole("rowheader", { name: "Not in a lot" });
    expect(unallocated.parentElement).toHaveTextContent("$40.00");
    const totals = within(screen.getByRole("region", { name: "XLOT totals" }));
    expect(totals.getByText("Cost basis").parentElement).toHaveTextContent("Cost basis$95.00from Plaid");
    // With the shares not in a lot, the Total row is the holding's.
    const total = within(screen.getByRole("table", { name: "Lots" })).getByRole("rowheader", { name: "Total" }).parentElement!;
    expect(total).toHaveTextContent("Total10$95.00$160.00+$80.00");
  });

  it("reads lots beyond the feed's count as a sale not yet captured, a pick of the holding's lots", async () => {
    mockApi({
      ...feedDetailMocks(),
      "GET /positions/{position_id}/lots": ok({
        ...feedLots,
        position: { ...feedPosition, quantity: "5", market_value: "100", cost_basis: "45", unrealized_gain: "55",
          cost_source: "feed" },
        summary: { ...feedLots.summary, over_count: "3" },
        lots_total: { quantity: "8", cost_basis: "80", market_value: "160", unrealized_gain: "80" },
      }),
    });
    renderWithProviders(holdingRoutes(), { route: feedRoute });
    const line = await screen.findByText("Lots hold 3 more shares than Plaid reports: a sale not yet captured.");
    // The Total row adds up its lot rows; the tiles keep the holding's.
    const total = within(screen.getByRole("table", { name: "Lots" })).getByRole("rowheader", { name: "Total" }).parentElement!;
    expect(total).toHaveTextContent("Total8$80.00$160.00+$80.00");
    const totals = within(screen.getByRole("region", { name: "XLOT totals" }));
    expect(totals.getByText("Shares").parentElement).toHaveTextContent("Shares5");
    expect(totals.getByText("Value").parentElement).toHaveTextContent("Value$100.00");
    const picked = pickedItem(line.closest<HTMLElement>("[data-agent-pickable]")!);
    expect(picked?.anchor).toEqual({ kind: "lot", account_id: "feed", symbol: "XLOT" });
    expect(picked?.questions).toBe("lot.over_count");
  });

  it("lists the broker's closed lots with no lot under Show closed lots, and voids one", async () => {
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
    mockApi({
      ...feedDetailMocks(),
      "GET /positions/{position_id}/lots": (init) => ok({
        ...feedLots,
        closed: init.params?.query?.show_closed ? [
          closedLot,
          { ...closedLot, id: "closed-2", acquired_on: "2022-03-01", disposed_on: "2024-06-03", quantity: "1",
            proceeds: null, realized_gain: null, wash_sale_adjustment: null, term: "long", cost_basis: "8" },
          { ...closedLot, id: "closed-3", disposed_on: "2024-05-01", voided: true, live: false },
        ] : [],
      }),
      "POST /lot-dispositions/{disposition_id}/void": ok({ ...closedLot, voided: true }),
    });
    const { user } = renderWithProviders(holdingRoutes(), { route: feedRoute });
    await screen.findByRole("table", { name: "Lots" });
    expect(screen.queryByRole("table", { name: "Closed lots" })).toBeNull();
    await user.click(screen.getByLabelText("Show closed lots"));
    const closed = await screen.findByRole("table", { name: "Closed lots" });
    const row = (day: string) => within(closed).getAllByRole("rowheader", { name: day })[0].parentElement!;
    expect(row("Jan 10, 2023")).toHaveTextContent("Nov 4, 2024");
    expect(row("Jan 10, 2023")).toHaveTextContent("$40.00$70.00+$30.00Long$5.00");
    expect(row("Mar 1, 2022")).toHaveTextContent("no sale");
    const voided = within(closed).getAllByRole("rowheader", { name: "Jan 10, 2023" })[1].parentElement!;
    expect(voided).toHaveTextContent("Voided");
    expect(within(voided).queryByRole("button", { name: /Void/ })).toBeNull();
    await user.click(within(row("Jan 10, 2023")).getByRole("button", { name: "Void" }));
    expect(confirm).toHaveBeenCalled();
    expect(apiMock.POST).toHaveBeenCalledWith("/lot-dispositions/{disposition_id}/void", {
      params: { path: { disposition_id: "closed-1" } },
    });
    // No pick until the sale kind comes (#1346): not the holding either.
    expect(row("Jan 10, 2023").closest("[data-agent-pickable]")).toBeNull();
    confirm.mockRestore();
  });

  it("lists a closed lot a capture drew from a lot in its drawer, with its capture and Void", async () => {
    const restoreModal = stubModal();
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
    mockApi({
      ...feedDetailMocks(),
      "GET /lots/{lot_id}": ok({
        ...lot, cost_basis: "100", external_ref: null, external_ref_withheld: false, status: "open",
        opening: null, vest: null,
        disposition_rows: [{ ...closedLot, lot_id: "lot", disposed_on: "2025-01-15", quantity: "2", term: "short" }],
      }),
      "POST /lot-dispositions/{disposition_id}/void": ok({ ...closedLot, voided: true }),
    });
    const { user, unmount } = renderWithProviders(holdingRoutes(), { route: feedRoute });
    try {
      await user.click(await screen.findByRole("button", { name: "Feb 29, 2024" }));
      const dialog = within(await screen.findByRole("dialog", { name: "Lot acquired Feb 29, 2024" }));
      const history = within(dialog.getByRole("region", { name: "History" }));
      expect(await history.findByText("Jan 15, 2025 · Sold 2 shares")).toBeVisible();
      expect(history.getByText("Closed lot from the capture of Dec 1, 2024")).toBeVisible();
      expect(history.getByText(/Proceeds \$70.00/)).toHaveTextContent("basis $40.00 · gain +$30.00, short-term · wash sale $5.00");
      expect(history.queryByRole("link", { name: "Open the sale in the register" })).toBeNull();
      await user.click(history.getByRole("button", { name: "Void" }));
      expect(apiMock.POST).toHaveBeenCalledWith("/lot-dispositions/{disposition_id}/void", {
        params: { path: { disposition_id: "closed-1" } },
      });
    } finally {
      unmount();
      confirm.mockRestore();
      restoreModal();
    }
  });

  it("reaches a symbol the feed no longer holds by its position, with its closed lots", async () => {
    const soldOut = { ...feedPosition, quantity: "0", market_value: null, cost_basis: "0", cost_source: "lots",
      unrealized_gain: null, gain_pct: null };
    mockApi({
      ...feedDetailMocks(),
      "GET /accounts/{account_id}/positions": ok([soldOut]),
      "GET /holdings/portfolio": portfolioRoute([{ ...feedSummary, lines: [] }]),
      "GET /positions/{position_id}/lots": (init) => ok({
        ...feedLots, lots: [], position: soldOut,
        summary: { ...feedLots.summary, open_lots: 0 },
        closed: init.params?.query?.show_closed ? [closedLot] : [],
      }),
    });
    const { user } = renderWithProviders(holdingRoutes(), { route: feedRoute });
    const totals = within(await screen.findByRole("region", { name: "XLOT totals" }));
    expect(totals.getByText("Shares").parentElement).toHaveTextContent("Shares0");
    expect(totals.queryByText(/from your lots/)).toBeNull();
    await user.click(screen.getByLabelText("Show closed lots"));
    expect(await screen.findByRole("table", { name: "Closed lots" })).toHaveTextContent("Nov 4, 2024");
  });

  it("shows a feed symbol with no lots yet from the newest set, with an empty Lots card", async () => {
    mockApi({ ...feedDetailMocks(), "GET /accounts/{account_id}/positions": ok([]) });
    renderWithProviders(holdingRoutes(), { route: feedRoute });
    const card = await screen.findByRole("region", { name: "Lots" });
    expect(card).toHaveTextContent("No lots yet.");
    expect(within(screen.getByRole("region", { name: "XLOT totals" })).getByText("$45.00")).toBeVisible();
    expect(apiMock.GET.mock.calls.some(([path]) => path === "/positions/{position_id}/lots")).toBe(false);
  });

  it("opens the lot import from the empty Lots card, offering the holding's symbol", async () => {
    const restoreModal = stubModal();
    try {
      mockApi({
        ...feedDetailMocks(),
        "GET /accounts/{account_id}/positions": ok([]),
        "POST /accounts/{account_id}/lot-imports": fail(422, {
          code: "columns_not_found", message: "no column for symbol", row: null, column: null,
          missing: ["symbol"], columns: ["Date Acquired", "Quantity"],
        }),
      });
      const { user } = renderWithProviders(holdingRoutes(), { route: feedRoute });
      const card = within(await screen.findByRole("region", { name: "Lots" }));
      await user.click(card.getByRole("button", { name: "Import lots" }));
      const dialog = within(screen.getByRole("dialog", { name: "Import lots" }));
      await user.upload(dialog.getByLabelText("File"), new File(["Date Acquired,Quantity\n2025-01-02,3\n"], "x.csv"));
      expect(await dialog.findByLabelText("Symbol")).toHaveValue("XLOT");
      expect(apiMock.POST.mock.calls.at(-1)?.[1]?.params).toEqual({ path: { account_id: "feed" } });
      await user.click(dialog.getByRole("button", { name: "Close" }));
    } finally {
      restoreModal();
    }
  });

  it("offers no lot import on a closed account", async () => {
    mockApi({
      ...feedDetailMocks(),
      "GET /accounts/{account_id}": ok({ ...feedAccount, closed_at: "2026-10-01T00:00:00Z" }),
      "GET /accounts/{account_id}/positions": ok([]),
    });
    renderWithProviders(holdingRoutes(), { route: feedRoute });
    const card = within(await screen.findByRole("region", { name: "Lots" }));
    expect(card.getByText("No lots yet.")).toBeVisible();
    expect(card.queryByRole("button", { name: "Import lots" })).toBeNull();
  });

  it("shows the Vesting card on a feed account", async () => {
    mockApi({
      ...feedDetailMocks(),
      "GET /accounts/{account_id}/holdings/summary": ok({ ...feedSummary, unvested: [award] }),
      "GET /accounts/{account_id}/awards": ok({ unvested: [award], awards: [activeAward], capture: null }),
    });
    renderWithProviders(holdingRoutes(), { route: feedRoute });
    expect(await screen.findByRole("region", { name: "Vesting" })).toBeVisible();
    expect(screen.getByRole("region", { name: "Lots" })).toBeVisible();
  });
});

describe("feed holdings: review fixes (#1324)", () => {
  it("opens a feed holding named by a description, which no position can have", async () => {
    const fund = { ...feedLine, symbol: "TARGET 2045 TRUST", name: null };
    mockApi({
      ...feedDetailMocks(),
      "GET /accounts/{account_id}/positions": ok([]),
      "GET /holdings/portfolio": portfolioRoute([{ ...feedSummary, lines: [fund] }]),
    });
    renderWithProviders(holdingRoutes(), { route: "/accounts/feed/holdings/TARGET%202045%20TRUST" });
    const totals = within(await screen.findByRole("region", { name: "TARGET 2045 TRUST totals" }));
    expect(totals.getByText("$45.00")).toBeVisible();
    expect(screen.getByRole("region", { name: "Lots" })).toHaveTextContent("No lots yet.");
    expect(apiMock.GET).toHaveBeenCalledWith("/accounts/{account_id}/positions", {
      params: { path: { account_id: "feed" }, query: { include_closed: true, symbol: "TARGET 2045 TRUST" } },
    });
  });

  it("offers no Void on a closed account", async () => {
    const restoreModal = stubModal();
    mockApi({
      ...feedDetailMocks(),
      "GET /accounts/{account_id}": ok({ ...feedAccount, closed_at: "2025-02-01T00:00:00Z" }),
      "GET /positions/{position_id}/lots": (init) => ok({
        ...feedLots, closed: init.params?.query?.show_closed ? [closedLot] : [],
      }),
      "GET /lots/{lot_id}": ok({
        ...lot, cost_basis: "100", external_ref: null, external_ref_withheld: false, status: "open",
        opening: null, vest: null, disposition_rows: [{ ...closedLot, lot_id: "lot" }],
      }),
    });
    const { user, unmount } = renderWithProviders(holdingRoutes(), { route: feedRoute });
    try {
      await user.click(await screen.findByLabelText("Show closed lots"));
      const closed = await screen.findByRole("table", { name: "Closed lots" });
      expect(within(closed).getByRole("rowheader", { name: "Jan 10, 2023" })).toBeVisible();
      expect(within(closed).queryByRole("button", { name: "Void" })).toBeNull();
      await user.click(screen.getByRole("button", { name: "Feb 29, 2024" }));
      const history = within(within(await screen.findByRole("dialog")).getByRole("region", { name: "History" }));
      expect(await history.findByText("Closed lot from the capture of Dec 1, 2024")).toBeVisible();
      expect(history.queryByRole("button", { name: "Void" })).toBeNull();
    } finally {
      unmount();
      restoreModal();
    }
  });

  it("says nothing of a lot's source when it is unknown", async () => {
    mockApi({
      ...feedDetailMocks(),
      "GET /positions/{position_id}/lots": ok({
        ...feedLots,
        lots: [{ ...lot, acquisition: "unknown", plan: null }, { ...lot, id: "lot-2", acquired_on: "2024-05-01", acquisition: "buy", plan: null }],
      }),
    });
    renderWithProviders(holdingRoutes(), { route: feedRoute });
    const table = await screen.findByRole("table", { name: "Lots" });
    expect(within(table).queryByText("Unknown source")).toBeNull();
    expect(within(table).getByText("Buy")).toBeVisible();
  });
});
