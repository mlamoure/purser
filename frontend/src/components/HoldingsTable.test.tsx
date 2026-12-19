import { useState } from "react";
import { screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { apiMock, mockApi, ok, type CallInit } from "../test/api";
import { holdingLine, portfolioAccountOut, portfolioOut } from "../test/fixtures";
import { renderWithProviders } from "../test/render";
import type { PerformanceView } from "../lib/performance";
import { pickedItem } from "../agent-ui/Pickable";
import { COLUMN_SETS_KEY, columnSetOf, type ColumnSet } from "../lib/holdingColumns";
import { AccountHoldings, GROUP_BY_OPTIONS, HOLDINGS_VIEW_KEY, HoldingsTable, useHoldingsView, type Portfolio } from "./HoldingsTable";

/** The tab as the account page holds it: the period, as-of day and
 * benchmarks in the page's state. */
function Harness({ onEditPositions }: { onEditPositions?: () => void }) {
  const [remembered, remember] = useHoldingsView();
  const [view, setView] = useState<Omit<PerformanceView, "period">>({ start: "", end: "", custom: false, benchmarks: null });
  return (
    <AccountHoldings accountId="a-1" view={{ ...view, period: remembered.period }}
      onChange={({ period, ...rest }) => {
        if (period) remember({ period });
        setView((v) => ({ ...v, ...rest }));
      }}
      onEditPositions={onEditPositions} />
  );
}

beforeEach(() => {
  window.localStorage.clear();
  // The account's positions, read for its sold holdings (#1324): none.
  mockApi({ "GET /accounts/{account_id}/positions": ok([]) });
});

describe("useHoldingsView: one view however many hold it (#1412)", () => {
  /** One holder of the view, as the account page, its Holdings tab and a
   * holding's Performance card each are: it shows what it holds and
   * changes one field. */
  function Holder({ name, change }: { name: string; change: Parameters<ReturnType<typeof useHoldingsView>[1]>[0] }) {
    const [view, setView] = useHoldingsView();
    return (
      <div>
        <output aria-label={name}>{`${view.columns} ${view.period}`}</output>
        <button type="button" onClick={() => setView(change)}>{name}</button>
      </div>
    );
  }

  it("keeps one holder's change when another changes a different field", async () => {
    const { user } = renderWithProviders(
      <>
        <Holder name="Holdings tab" change={{ columns: "tax" }} />
        <Holder name="Performance card" change={{ period: "ytd" }} />
      </>,
    );
    await user.click(screen.getByRole("button", { name: "Holdings tab" }));
    await user.click(screen.getByRole("button", { name: "Performance card" }));
    expect(JSON.parse(window.localStorage.getItem(HOLDINGS_VIEW_KEY)!)).toMatchObject({ columns: "tax", period: "ytd" });
    expect(screen.getByLabelText("Holdings tab")).toHaveTextContent("tax ytd");
    expect(screen.getByLabelText("Performance card")).toHaveTextContent("tax ytd");
  });
});

describe("AccountHoldings (#1343)", () => {
  it("shows the account's totals and its holdings, scoped to the account", async () => {
    mockApi({ "GET /holdings/portfolio": ok(portfolioOut([portfolioAccountOut({ account_id: "a-1" })])) });
    const edit = vi.fn();
    const { user } = renderWithProviders(<Harness onEditPositions={edit} />);
    const tiles = await screen.findByText("Securities");
    expect(tiles.parentElement).toHaveTextContent("$1,900.00");
    expect(screen.getByText("on shares with a known cost").parentElement).toHaveTextContent("Total gain+$400.00");
    expect(screen.getByText("on shares with a known cost")).toBeInTheDocument();
    const table = within(screen.getByRole("table", { name: "Holdings" }));
    expect(table.getByRole("link", { name: "AAAA" })).toHaveAttribute("href", "/accounts/a-1/holdings/AAAA");
    expect(table.queryByText("Example Brokerage")).not.toBeInTheDocument();
    expect(table.getAllByRole("row").at(-1)).toHaveTextContent("Cash$500.0020.83%");
    expect(apiMock.GET).toHaveBeenCalledWith("/holdings/portfolio", { params: { query: { account: "a-1" } } });
    await user.click(screen.getByRole("button", { name: "Edit positions" }));
    expect(edit).toHaveBeenCalled();
  });
});

describe("AccountHoldings: Import lots (#1324)", () => {
  it("opens the lot import for the account", async () => {
    // jsdom has the dialog element, with no top-layer methods.
    Object.defineProperties(HTMLDialogElement.prototype, {
      showModal: { configurable: true, value(this: HTMLDialogElement) { this.open = true; } },
      close: { configurable: true, value(this: HTMLDialogElement) { this.open = false; } },
    });
    try {
      mockApi({ "GET /holdings/portfolio": ok(portfolioOut([portfolioAccountOut({ account_id: "a-1" })])) });
      const { user } = renderWithProviders(<Harness />);
      await user.click(await screen.findByRole("button", { name: "Import lots" }));
      const dialog = screen.getByRole("dialog", { name: "Import lots" });
      await user.click(within(dialog).getByRole("button", { name: "Close" }));
      expect(screen.queryByRole("dialog", { name: "Import lots" })).not.toBeInTheDocument();
    } finally {
      Reflect.deleteProperty(HTMLDialogElement.prototype, "showModal");
      Reflect.deleteProperty(HTMLDialogElement.prototype, "close");
    }
  });
});

describe("AccountHoldings: no lot import on a closed account (#1324)", () => {
  it("hides Import lots", async () => {
    mockApi({ "GET /holdings/portfolio": ok(portfolioOut([portfolioAccountOut({ account_id: "a-1" })])) });
    renderWithProviders(
      <AccountHoldings accountId="a-1" closed view={{ start: "", end: "", custom: false, benchmarks: null, period: "1y" }}
        onChange={() => {}} />,
    );
    await screen.findByText("Securities");
    expect(screen.queryByRole("button", { name: "Import lots" })).not.toBeInTheDocument();
  });
});

describe("AccountHoldings: Performance columns and as of (#1344)", () => {
  const lastQuery = () => apiMock.GET.mock.calls.filter(([path]) => path === "/holdings/portfolio").at(-1)?.[1]?.params?.query;

  it("opens a remembered Performance column set as Performance, with its period", async () => {
    window.localStorage.setItem(HOLDINGS_VIEW_KEY, JSON.stringify({ columns: "performance", period: "3m" }));
    mockApi({ "GET /holdings/portfolio": ok(portfolioOut([portfolioAccountOut({ account_id: "a-1" })])) });
    const { user } = renderWithProviders(<Harness />);
    const table = await screen.findByRole("table", { name: "Holdings" });
    expect(within(table).getByRole("columnheader", { name: "Your return" })).toBeInTheDocument();
    expect(screen.getByRole("group", { name: "Columns" })).toHaveTextContent("SimplePerformanceTax");
    expect(lastQuery()).toEqual({ account: "a-1", period: "3m" });
    await user.click(within(screen.getByRole("group", { name: "Period" })).getByRole("button", { name: "YTD" }));
    await vi.waitFor(() => expect(lastQuery()).toEqual({ account: "a-1", period: "ytd" }));
  });

  it("re-values the account as of a past day", async () => {
    mockApi({ "GET /holdings/portfolio": ok(portfolioOut([portfolioAccountOut({ account_id: "a-1" })])) });
    const { user } = renderWithProviders(<Harness />);
    const asOf = await screen.findByLabelText("As of");
    await user.clear(asOf);
    await user.type(asOf, "2026-06-30");
    await user.tab();
    await vi.waitFor(() => expect(lastQuery()).toEqual({ account: "a-1", as_of: "2026-06-30" }));
    expect(screen.queryByRole("group", { name: "Period" })).not.toBeInTheDocument();
  });
});

describe("HoldingsTable grouped by asset class (#1345 C2)", () => {
  /** A 54/46 blend held in two accounts, a fund set by the agent, a coin,
   * an unclassified stock and the accounts' cash, as GET
   * /holdings/portfolio?group_by=asset_class answers: each row scaled to its
   * part, its parts the account lines scaled. */
  const line = (symbol: string, value: string, over: Parameters<typeof holdingLine>[0] = {}) => ({
    ...holdingLine({ symbol, market_value: value, quantity: "10.000000", ...over }),
    manual_price: false, short_term_gain: null, long_term_gain: null,
  });
  const accounts = [
    portfolioAccountOut({
      account_id: "a-1", name: "Example Brokerage", cash: "100.0000", total: "1800.0000",
      lines: [line("BLND", "1000.0000", { name: "Example Target Fund" }), line("BNDX", "500.0000"), line("SOLO", "200.0000")],
    }),
    portfolioAccountOut({
      account_id: "a-2", name: "Example IRA", cash: "0.0000", total: "500.0000",
      lines: [line("BLND", "500.0000", { name: "Example Target Fund" })],
    }),
  ];
  const holding = (symbol: string, value: string, over: Partial<Portfolio["sections"][number]["holdings"][number]> = {}) => ({
    symbol, currency: "USD", name: null, kind: "security", quantity: "10.000000", price: "100.000000",
    market_value: value, cost_basis: null, unrealized_gain: null, gain_pct: null, weight_pct: null,
    short_term_gain: null, long_term_gain: null, account_ids: ["a-1"], parts: [],
    manual_price: false, stale_price: false, no_price: false, unpriceable: false, value_out_of_range: false,
    part_pct: "100.0000", mix_from: "set" as const, mix_origin: "manual" as const, ...over,
  });
  const blend = (value: string, pct: string, parts: [string, string][]) => holding("BLND", value, {
    name: "Example Target Fund", part_pct: pct, account_ids: ["a-1", "a-2"],
    parts: parts.map(([id, v]) => ({ account_id: id, line: 0, weight_pct: null, scaled: { ...line("BLND", v), name: "Example Target Fund" } })),
  });
  const data: Portfolio = portfolioOut(accounts, {
    group_by: "asset_class",
    sections: [
      { key: "us_stocks", account_ids: ["a-1", "a-2"], currency: "USD", total: "810.0000", unrealized_gain: null,
        holdings: [blend("810.0000", "54.0000", [["a-1", "540.0000"], ["a-2", "270.0000"]])] },
      { key: "bonds", account_ids: ["a-1", "a-2"], currency: "USD", total: "1190.0000", unrealized_gain: null,
        holdings: [blend("690.0000", "46.0000", [["a-1", "460.0000"], ["a-2", "230.0000"]]),
          holding("BNDX", "500.0000", { mix_origin: "agent" })] },
      { key: "cash", account_ids: ["a-1"], currency: "USD", total: "100.0000", unrealized_gain: null, holdings: [], cash: "100.0000" },
      { key: "unclassified", account_ids: ["a-1"], currency: "USD", total: "200.0000", unrealized_gain: null,
        holdings: [holding("SOLO", "200.0000", { mix_from: null, mix_origin: null })] },
    ],
  });
  const rowOf = (text: string) => screen.getAllByRole("row").find((r) => r.textContent?.includes(text))!;
  const anchorAt = (node: Element) => pickedItem(node.closest<HTMLElement>("[data-agent-pickable]")!)?.anchor;

  it("is a Group by choice the view remembers", () => {
    expect(GROUP_BY_OPTIONS).toContainEqual({ value: "asset_class", label: "Asset class" });
    window.localStorage.setItem(HOLDINGS_VIEW_KEY, JSON.stringify({ groupBy: "asset_class" }));
    let remembered: string | undefined;
    function Read() {
      remembered = useHoldingsView()[0].groupBy;
      return null;
    }
    renderWithProviders(<Read />);
    expect(remembered).toBe("asset_class");
  });

  it("heads each class with its total, and says what part of a blend counts there and who set its mix", () => {
    renderWithProviders(<HoldingsTable data={data} columns="simple" find="" />);
    expect(screen.getByRole("rowheader", { name: /^US stocks/ })).toHaveTextContent("$810.00");
    expect(screen.getByRole("rowheader", { name: /^Bonds/ })).toHaveTextContent("$1,190.00");
    expect(screen.getByRole("rowheader", { name: /^Unclassified/ })).toHaveTextContent("$200.00");
    const rows = screen.getAllByRole("row").filter((r) => r.textContent?.includes("BLND"));
    expect(rows[0]).toHaveTextContent("Example Target Fund · 54% of it · set by you");
    expect(rows[0]).toHaveTextContent("$810.00");
    expect(rows[1]).toHaveTextContent("46% of it · set by you");
    // A whole security in one class: its accounts, and who set it.
    expect(rowOf("BNDX")).toHaveTextContent("BNDX1 account · set by your agent");
    expect(rowOf("SOLO")).toHaveTextContent("SOLO1 account");
    expect(rowOf("SOLO")).not.toHaveTextContent("set by");
  });

  it("opens a row to its account lines, each scaled to the part", async () => {
    const { user } = renderWithProviders(<HoldingsTable data={data} columns="simple" find="" />);
    const us = screen.getByRole("button", { name: "Show or hide BLND's 2 accounts in US stocks" });
    await user.click(us);
    expect(screen.getByRole("button", { name: "Show or hide BLND's 2 accounts in Bonds" })).toHaveAttribute("aria-expanded", "false");
    expect(rowOf("Example IRA")).toHaveTextContent("$270.00");
    expect(rowOf("Example Brokerage")).toHaveTextContent("$540.00");
    expect(rowOf("Example Brokerage")).not.toHaveTextContent("$1,000.00");
  });

  it("ends the Cash section with the cash in the accounts", () => {
    renderWithProviders(<HoldingsTable data={data} columns="simple" find="" />);
    const cash = screen.getByRole("rowheader", { name: /^Cash/ }).closest("tr")!;
    expect(cash).toHaveTextContent("$100.00");
    expect(cash.nextElementSibling).toHaveTextContent("Cash in your accounts$100.00");
  });

  it("picks the whole holding from a scaled row, never the part", async () => {
    const { user } = renderWithProviders(<HoldingsTable data={data} columns="simple" find="" />);
    const us = screen.getByRole("button", { name: "Show or hide BLND's 2 accounts in US stocks" });
    expect(anchorAt(us)).toEqual({ kind: "holding", symbol: "BLND", columns: "simple" });
    expect(pickedItem(us.closest<HTMLElement>("[data-agent-pickable]")!)?.label).toBe("Holding · BLND across 2 accounts");
    await user.click(us);
    expect(anchorAt(within(rowOf("Example IRA")).getByRole("link", { name: "Example IRA" })))
      .toEqual({ kind: "holding", symbol: "BLND", account_id: "a-2", columns: "simple" });
  });
});

describe("AccountHoldings: sold holdings (#1324)", () => {
  const positions = (rows: Record<string, unknown>[]) => ok(rows.map((row, i) => ({
    id: `p${i}`, name: null, closed_at: null, ...row,
  })));

  it("lists the positions that hold no shares today, each a link to its holding page", async () => {
    mockApi({
      "GET /holdings/portfolio": ok(portfolioOut([portfolioAccountOut({ account_id: "a-1" })])),
      "GET /accounts/{account_id}/positions": positions([
        { symbol: "XOLD", name: "Old fund", quantity: "0" },
        { symbol: "XBACK", quantity: "0", closed_at: "2025-01-01T00:00:00Z" },
        { symbol: "XBACK", quantity: "5" },
        { symbol: "XGONE", quantity: "0.0000000000", closed_at: "2024-06-01T00:00:00Z" },
        { symbol: "AAAA", quantity: "10" },
      ]),
    });
    const { user } = renderWithProviders(<Harness />);
    const toggle = await screen.findByRole("button", { name: "Sold holdings" });
    expect(apiMock.GET).toHaveBeenCalledWith("/accounts/{account_id}/positions", {
      params: { path: { account_id: "a-1" }, query: { include_closed: true } },
    });
    expect(screen.queryByRole("link", { name: "XOLD" })).toBeNull();
    await user.click(toggle);
    const list = within(screen.getByRole("list", { name: "Sold holdings" }));
    expect(list.getByRole("link", { name: "XOLD" })).toHaveAttribute("href", "/accounts/a-1/holdings/XOLD");
    expect(list.getByRole("link", { name: "XGONE" })).toHaveAttribute("href", "/accounts/a-1/holdings/XGONE");
    expect(list.queryByRole("link", { name: "XBACK" })).toBeNull();
    expect(list.queryByRole("link", { name: "AAAA" })).toBeNull();
  });

  it("shows no Sold holdings when every position holds shares", async () => {
    mockApi({
      "GET /holdings/portfolio": ok(portfolioOut([portfolioAccountOut({ account_id: "a-1" })])),
      "GET /accounts/{account_id}/positions": positions([{ symbol: "AAAA", quantity: "10" }]),
    });
    renderWithProviders(<Harness />);
    await screen.findByRole("table", { name: "Holdings" });
    await vi.waitFor(() => expect(apiMock.GET).toHaveBeenCalledWith("/accounts/{account_id}/positions", expect.anything()));
    expect(screen.queryByRole("button", { name: "Sold holdings" })).toBeNull();
  });
});

describe("Custom column sets (#1347, decision 372)", () => {
  /** A set the person saved: Value, the price date, the period's money
   * added, and the lots' cost basis, in that order. */
  const mine: ColumnSet = { id: "set-1", name: "Mine", builtIn: false, columns: ["price_as_of", "value", "added", "cost_basis"] };
  const lotLine = {
    ...holdingLine({ symbol: "EXCO", position_id: "pos-1", open_lots: 1, market_value: "3000.0000", cost_basis: "2000.0000",
      price_as_of: "2026-11-19" }),
    manual_price: false, short_term_gain: null, long_term_gain: null,
    performance: { added: "100.0000", basis: "1900.0000", gain: "50.0000", paid_out: "0", reason: null,
      return: { value: "2.50", basis: "whole_period" as const }, vs_benchmark_points: null },
  };
  const account = portfolioAccountOut({
    account_id: "a-1", total: "3500.0000", cash: "500.0000", cash_weight_pct: "14.29", lines: [lotLine],
    performance: { added: "300.0000", basis: "3000.0000", gain: "200.0000", paid_out: "0", reason: null,
      return: { value: "6.50", basis: "whole_period" as const }, vs_benchmark_points: null },
  });
  const lots = {
    lots: [{ id: "lot-1", acquired_on: "2023-03-01", acquisition: "buy", plan: null, term: "long", long_on: null, remaining: "40",
      market_value: "2400.0000", current_basis_per_share: "40.00", remaining_basis: "1600.0000", unrealized_gain: "800.0000",
      gain_pct: "50.00", total_return: { value: "18.20", basis: "yearly" } }],
    summary: { unallocated_quantity: "2.5", open_lots: 1 },
    unallocated_value: "150.0000", total: 1, next_cursor: "more", position: {},
  };
  const cellsOf = (row: HTMLElement) => within(row).getAllByRole("cell").map((cell) => cell.textContent);
  const rowOf = (text: string) => screen.getAllByRole("row").find((r) => r.textContent?.includes(text))!;
  const lotsQuery = () => apiMock.GET.mock.calls.filter(([path]) => path === "/positions/{position_id}/lots").at(-1)?.[1]?.params?.query;

  it("draws the set's columns in its order on account, line, lot, Not in a lot and Cash rows", async () => {
    mockApi({ "GET /positions/{position_id}/lots": ok(lots) });
    const { user } = renderWithProviders(<HoldingsTable data={portfolioOut([account])} columns={mine} find="" />);
    expect(screen.getAllByRole("columnheader").map((h) => h.textContent)).toEqual(["Holding", "Price date", "Value", "You added", "Cost basis"]);
    // A period column: the account heading draws its own cells.
    expect(cellsOf(rowOf("Example Brokerage")).slice(1)).toEqual(["—", "$3,500.00", "+$300.00", "$1,500.00"]);
    expect(cellsOf(rowOf("EXCO")).slice(1)).toEqual(["Nov 19, 2026", "$3,000.00", "+$100.00", "$2,000.00"]);
    expect(cellsOf(rowOf("Cash")).slice(1)).toEqual(["", "$500.00", "", ""]);
    await user.click(screen.getByRole("button", { name: "Show or hide EXCO's 1 lot" }));
    expect(cellsOf(await screen.findByText("Mar 1, 2023").then((c) => c.closest("tr")!)).slice(1))
      .toEqual(["—", "$2,400.00", "—", "$1,600.00"]);
    expect(cellsOf(rowOf("Not in a lot")).slice(1)).toEqual(["—", "$150.00", "—", "unknown"]);
    // Full-width rows span the holding column and the set's four.
    expect(screen.getByRole("link", { name: "Every lot of EXCO" }).closest("td")).toHaveAttribute("colspan", "5");
    // No return column: the lots are read without their returns.
    expect(lotsQuery()).toEqual({ limit: 200 });
  });

  it("draws the account heading full width when the set has no period column", () => {
    const plain: ColumnSet = { ...mine, columns: ["value", "shares", "lots"] };
    renderWithProviders(<HoldingsTable data={portfolioOut([account])} columns={plain} find="" />);
    const heading = rowOf("Example Brokerage");
    expect(within(heading).getAllByRole("cell")).toHaveLength(1);
    expect(within(heading).getByRole("cell")).toHaveAttribute("colspan", "4");
    expect(heading).toHaveTextContent("$3,500.00");
    expect(cellsOf(rowOf("EXCO")).slice(1)).toEqual(["$3,000.00", "1", "1"]);
  });

  it("reads the lots' returns when the set has Your return", async () => {
    mockApi({ "GET /positions/{position_id}/lots": ok(lots) });
    const withReturn: ColumnSet = { ...mine, columns: ["value", "return"] };
    const { user } = renderWithProviders(<HoldingsTable data={portfolioOut([account])} columns={withReturn} find="" />);
    await user.click(screen.getByRole("button", { name: "Show or hide EXCO's 1 lot" }));
    expect(await screen.findByText("18.2%/yr")).toBeInTheDocument();
    expect(lotsQuery()).toEqual({ limit: 200, returns: true, benchmark: "none" });
  });

  it("keeps the set's first three narrow-safe columns at phone width", () => {
    const wide: ColumnSet = { ...mine, columns: ["shares", "value", "total_gain", "long_term", "short_term"] };
    renderWithProviders(<HoldingsTable data={portfolioOut([account])} columns={wide} find="" />);
    const hidden = screen.getAllByRole("columnheader").slice(1).map((h) => h.classList.contains("hidden"));
    expect(hidden).toEqual([true, false, false, false, true]);
  });

  it("picks a holding under a saved set as custom, with the period its period columns show", async () => {
    window.localStorage.setItem(COLUMN_SETS_KEY, JSON.stringify([{ id: "set-1", name: "Mine", columns: mine.columns }]));
    window.localStorage.setItem(HOLDINGS_VIEW_KEY, JSON.stringify({ columns: "set-1", period: "3m" }));
    mockApi({ "GET /holdings/portfolio": ok(portfolioOut([account])) });
    renderWithProviders(<Harness />);
    const link = await screen.findByRole("link", { name: "EXCO" });
    expect(pickedItem(link.closest<HTMLElement>("[data-agent-pickable]")!)?.anchor)
      .toEqual({ kind: "holding", symbol: "EXCO", account_id: "a-1", period: "3m", columns: "custom" });
  });
});

describe("AccountHoldings: choosing and customizing columns (#1347)", () => {
  beforeEach(() => {
    Object.defineProperties(HTMLDialogElement.prototype, {
      showModal: { configurable: true, value(this: HTMLDialogElement) { this.open = true; } },
      close: { configurable: true, value(this: HTMLDialogElement) { this.open = false; } },
    });
  });
  afterEach(() => {
    Reflect.deleteProperty(HTMLDialogElement.prototype, "showModal");
    Reflect.deleteProperty(HTMLDialogElement.prototype, "close");
  });
  const lastQuery = () => apiMock.GET.mock.calls.filter(([path]) => path === "/holdings/portfolio").at(-1)?.[1]?.params?.query;
  const heads = () => screen.getAllByRole("columnheader").map((h) => h.textContent);
  const portfolio = () => mockApi({
    "GET /holdings/portfolio": (init: CallInit) => ok(portfolioOut([portfolioAccountOut({ account_id: "a-1" })], {
      benchmark: init.params?.query?.period ? { symbol: "VTI", as_of: "2026-11-20", reason: null } : null,
    })),
  });

  /** The built-in pills: none pressed while a saved set is shown. */
  const pills = () => within(screen.getByRole("group", { name: "Columns" })).getAllByRole("button")
    .map((b) => [b.textContent, b.getAttribute("aria-pressed")]);
  const choose = async (user: { click: (e: Element) => Promise<void> }, trigger: string, item: string) => {
    await user.click(screen.getByRole("button", { name: trigger }));
    await user.click(await screen.findByRole(item === "New set…" || item === "Customize…" ? "menuitem" : "menuitemradio", { name: item }));
  };

  it("saves a new set from the menu, shows it, asks the period read for its period column, and remembers it", async () => {
    portfolio();
    const { user } = renderWithProviders(<Harness />);
    await screen.findByRole("table", { name: "Holdings" });
    // With no saved set chosen there is nothing to customize: a new set
    // starts from the set on screen.
    await user.click(screen.getByRole("button", { name: "Your sets" }));
    expect(screen.queryByRole("menuitem", { name: "Customize…" })).toBeNull();
    await user.click(screen.getByRole("menuitem", { name: "New set…" }));
    const dialog = within(screen.getByRole("dialog", { name: "New column set" }));
    await user.type(dialog.getByLabelText("Name"), "Income");
    await user.click(dialog.getByRole("checkbox", { name: /Paid out/ }));
    await user.click(dialog.getByRole("button", { name: "Move Paid out up" }));
    await user.click(dialog.getByRole("button", { name: "Save" }));
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(pills()).toEqual([["Simple", "false"], ["Performance", "false"], ["Tax", "false"]]);
    await user.click(screen.getByRole("button", { name: "Income" }));
    expect(screen.getByRole("menuitemradio", { name: "Income" })).toHaveAttribute("aria-checked", "true");
    await user.keyboard("{Escape}");
    // Simple's five, with Paid out moved above Weight.
    await vi.waitFor(() => expect(heads()).toEqual(["Holding", "Shares", "Price", "Value", "Total gain", "Paid out", "Weight"]));
    expect(lastQuery()).toEqual({ account: "a-1", period: "1y" });
    expect(screen.getByRole("group", { name: "Period" })).toBeInTheDocument();
    const [stored] = JSON.parse(window.localStorage.getItem(COLUMN_SETS_KEY)!);
    expect(stored).toMatchObject({ name: "Income", columns: ["shares", "price", "value", "total_gain", "paid_out", "weight"] });
    expect(JSON.parse(window.localStorage.getItem(HOLDINGS_VIEW_KEY)!)).toMatchObject({ columns: stored.id });
  });

  it("restores a saved set from this browser, and falls back to Simple once it is deleted", async () => {
    window.localStorage.setItem(COLUMN_SETS_KEY, JSON.stringify([{ id: "set-1", name: "Lean", columns: ["value", "shares", "retired"] }]));
    window.localStorage.setItem(HOLDINGS_VIEW_KEY, JSON.stringify({ columns: "set-1" }));
    portfolio();
    const { user } = renderWithProviders(<Harness />);
    await screen.findByRole("table", { name: "Holdings" });
    // The column the catalog no longer has is dropped.
    expect(heads()).toEqual(["Holding", "Value", "Shares"]);
    expect(lastQuery()).toEqual({ account: "a-1" });
    await choose(user, "Lean", "Customize…");
    const dialog = within(screen.getByRole("dialog", { name: "Edit column set" }));
    expect(dialog.getByLabelText("Name")).toHaveValue("Lean");
    await user.click(dialog.getByRole("button", { name: "Delete" }));
    expect(heads()).toEqual(["Holding", "Shares", "Price", "Value", "Total gain", "Weight"]);
    expect(pills()).toEqual([["Simple", "true"], ["Performance", "false"], ["Tax", "false"]]);
    await user.click(screen.getByRole("button", { name: "Your sets" }));
    expect(screen.queryByRole("menuitemradio")).toBeNull();
    expect(JSON.parse(window.localStorage.getItem(COLUMN_SETS_KEY)!)).toEqual([]);
  });

  it("keeps twelve sets with long names in a menu beside the three built-ins", async () => {
    const long = (i: number) => `${String(i).padStart(2, "0")} ${"x".repeat(37)}`;
    window.localStorage.setItem(COLUMN_SETS_KEY, JSON.stringify(
      Array.from({ length: 12 }, (_, i) => ({ id: `set-${i}`, name: long(i), columns: ["value", "shares"] }))));
    window.localStorage.setItem(HOLDINGS_VIEW_KEY, JSON.stringify({ columns: "set-11" }));
    portfolio();
    const { user } = renderWithProviders(<Harness />);
    await screen.findByRole("table", { name: "Holdings" });
    expect(pills()).toEqual([["Simple", "false"], ["Performance", "false"], ["Tax", "false"]]);
    // The trigger names the set shown, cut short to its width.
    const trigger = screen.getByRole("button", { name: long(11) });
    expect(trigger.querySelector(".truncate")).toHaveTextContent(long(11));
    await user.click(trigger);
    const items = screen.getAllByRole("menuitemradio");
    expect(items).toHaveLength(12);
    expect(items.every((item) => item.querySelector(".truncate"))).toBe(true);
    await user.click(screen.getByRole("menuitemradio", { name: long(3) }));
    expect(screen.getByRole("button", { name: long(3) })).toBeInTheDocument();
    expect(JSON.parse(window.localStorage.getItem(HOLDINGS_VIEW_KEY)!)).toMatchObject({ columns: "set-3" });
  });

  it("opens a view naming a set this browser no longer keeps as Simple", async () => {
    window.localStorage.setItem(HOLDINGS_VIEW_KEY, JSON.stringify({ columns: "set-gone" }));
    portfolio();
    renderWithProviders(<Harness />);
    await screen.findByRole("table", { name: "Holdings" });
    expect(within(screen.getByRole("group", { name: "Columns" })).getByRole("button", { name: "Simple" }))
      .toHaveAttribute("aria-pressed", "true");
    expect(columnSetOf("set-gone", []).id).toBe("simple");
  });

  it("keeps a saved set for the visit when this browser blocks storage", async () => {
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("blocked");
    });
    try {
      portfolio();
      const { user } = renderWithProviders(<Harness />);
      await screen.findByRole("table", { name: "Holdings" });
      await choose(user, "Your sets", "New set…");
      const dialog = within(screen.getByRole("dialog", { name: "New column set" }));
      await user.type(dialog.getByLabelText("Name"), "Lean");
      await user.click(dialog.getByRole("checkbox", { name: "Price" }));
      await user.click(dialog.getByRole("checkbox", { name: "Weight" }));
      await user.click(dialog.getByRole("button", { name: "Save" }));
      expect(heads()).toEqual(["Holding", "Shares", "Value", "Total gain"]);
      expect(screen.getByRole("button", { name: "Lean" })).toBeInTheDocument();
    } finally {
      vi.restoreAllMocks();
    }
  });
});
