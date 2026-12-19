import { cleanup, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { apiMock, mockApi, ok, type CallInit } from "../../test/api";
import { renderWithProviders } from "../../test/render";
import { taxHoldingOut, taxLotOut, taxUnsoldOut } from "../../test/fixtures";
import { pickedItem } from "../../agent-ui/Pickable";
import { NotSoldCard } from "./NotSold";

const reads = () =>
  apiMock.GET.mock.calls.filter(([p]) => p === "/investments/tax/unsold").map(([, init]) => init?.params?.query);

/** A lots page as GET /positions/{id}/lots answers it (synthetic). */
const lotsPage = {
  lots: [
    { id: "lot-1", acquired_on: "2023-03-01", acquisition: "buy", plan: null, term: "long", long_on: null,
      remaining: "10", market_value: "300.0000", current_basis_per_share: "50.00", remaining_basis: "500.0000",
      unrealized_gain: "-200.0000", gain_pct: "-40.00" },
    { id: "lot-2", acquired_on: "2026-08-10", acquisition: "buy", plan: null, term: "short", long_on: "2027-08-11",
      remaining: "10", market_value: "300.0000", current_basis_per_share: "20.00", remaining_basis: "200.0000",
      unrealized_gain: "100.0000", gain_pct: "50.00" },
  ],
  summary: { unallocated_quantity: "5", open_lots: 2 },
  unallocated_value: "150.0000",
  total: 2,
  next_cursor: null,
  position: {},
};

let restoreModal: () => void;

beforeEach(() => {
  const prototype = HTMLDialogElement.prototype;
  Object.defineProperties(prototype, {
    showModal: { configurable: true, value(this: HTMLDialogElement) { this.open = true; } },
    close: { configurable: true, value(this: HTMLDialogElement) { this.open = false; } },
  });
  restoreModal = () => {
    Reflect.deleteProperty(prototype, "showModal");
    Reflect.deleteProperty(prototype, "close");
  };
});

afterEach(() => {
  cleanup();
  restoreModal();
});

describe("Not sold yet (#1346)", () => {
  it("lists each holding with its lots' figures, what its row leaves out, and the totals", async () => {
    mockApi({
      "GET /investments/tax/unsold": ok(taxUnsoldOut({
        holdings: [
          taxHoldingOut({ not_in_lot: "5", lots_without_gain: 1 }),
          taxHoldingOut({ symbol: "BND", name: null, position_id: "p-2", lot_count: 0, lots_cost_basis: null,
            lots_value: null, short_term_gain: null, long_term_gain: null, not_in_lot: "4", market_value: "280.0000" }),
          taxHoldingOut({ symbol: "FXA", name: null, position_id: "p-3", lot_count: 0, lots_cost_basis: null,
            lots_value: null, short_term_gain: null, long_term_gain: null, over_count: "30", market_value: "700.0000" }),
        ],
      })),
    });
    renderWithProviders(<NotSoldCard scope={{ group: "brokerage" }} />);
    const card = await screen.findByRole("region", { name: "Not sold yet" });
    const table = await within(card).findByRole("table", { name: "Not sold yet" });
    expect(within(table).getAllByRole("columnheader").map((h) => h.textContent))
      .toEqual(["Holding", "Account", "Cost basis", "Value", "Short-term", "Long-term", "Lots"]);
    const rows = within(table).getAllByRole("row");
    expect(rows[1]).toHaveTextContent("VTITotal Market Index5 shares not in a lot · 1 lot without a gain; value and cost count the lots with a gain");
    expect(rows[1]).toHaveTextContent("Index Brokerage$700.00$600.00+$100.00-$200.002 lots");
    expect(rows[1]).toHaveAttribute("data-incomplete", "true");
    expect(rows[2]).toHaveTextContent("BNDIndex Brokerage—$280.00——No lotsImport lots");
    expect(rows[3]).toHaveTextContent("FXAIndex Brokerage—$700.00——not counted");
    expect(rows.at(-1)).toHaveTextContent("Total$700.00$600.00+$100.00-$200.00");
    expect(reads()).toEqual([{ group: "brokerage", view: "holding" }]);
  });

  it("opens a holding to its lots and the shares not in a lot", async () => {
    mockApi({
      "GET /investments/tax/unsold": ok(taxUnsoldOut()),
      "GET /positions/{position_id}/lots": ok(lotsPage),
    });
    const { user } = renderWithProviders(<NotSoldCard scope={{}} />);
    await user.click(await screen.findByRole("button", { name: "VTI lots" }));
    const table = screen.getByRole("table", { name: "Not sold yet" });
    expect(await within(table).findByText("Not in a lot")).toBeInTheDocument();
    const rows = within(table).getAllByRole("row");
    expect(rows[2]).toHaveTextContent("Mar 1, 202310 sh$500.00$300.00—-$200.00Long");
    expect(rows[3]).toHaveTextContent("Aug 10, 202610 sh$200.00$300.00+$100.00—long-term from Aug 11, 2027");
    expect(rows[4]).toHaveTextContent("Not in a lot5 shunknown$150.00——");
    expect(apiMock.GET).toHaveBeenCalledWith("/positions/{position_id}/lots", {
      params: { path: { position_id: "p-1" }, query: { limit: 200 } },
    });
  });

  it("lists every lot, or only those worth less than cost", async () => {
    mockApi({
      "GET /investments/tax/unsold": (init: CallInit) => ok(init.params?.query?.view === "holding"
        ? taxUnsoldOut()
        : init.params?.query?.view === "lot"
          ? taxUnsoldOut({ view: "lot", holdings: [], lots: [
            taxLotOut({ lot_id: "l-1", term: "long", gain: "-200.0000", cost_basis: "500.0000", value: "300.0000",
              acquired_on: "2023-03-01", quantity: "10" }),
            taxLotOut(),
          ], total: 2 })
          : taxUnsoldOut({ view: "losses", holdings: [], lots: [], total: 0,
            totals: { rows: 0, cost_basis: "0", value: "0", short_term_gain: "0", long_term_gain: "0" } })),
    });
    const { user } = renderWithProviders(<NotSoldCard scope={{}} />);
    const card = await screen.findByRole("region", { name: "Not sold yet" });
    await within(card).findByRole("table");
    await user.click(within(card).getByRole("button", { name: "By lot" }));
    const table = await within(card).findByRole("table", { name: "Not sold yet" });
    expect(await within(table).findByText("Mar 1, 2023 · 10 sh")).toBeInTheDocument();
    expect(within(table).getAllByRole("columnheader").at(-1)).toHaveTextContent("Term");
    const rows = within(table).getAllByRole("row");
    expect(rows[1]).toHaveTextContent("—-$200.00Long");
    expect(rows[2]).toHaveTextContent("+$20.00—long-term from Dec 22, 2026");
    await user.click(within(card).getByRole("button", { name: "Losses only" }));
    expect(await within(card).findByText("No lot is worth less than it cost.")).toBeInTheDocument();
    expect(reads().map((q) => q?.view)).toEqual(["holding", "lot", "losses"]);
  });

  it("names what the totals leave out, in one line", async () => {
    mockApi({
      "GET /investments/tax/unsold": ok(taxUnsoldOut({
        excluded: {
          not_in_lot: [{ account_id: "a-1", symbol: "VTI", quantity: "20" }],
          over_count: [{ account_id: "a-1", symbol: "FXA", quantity: "30" }],
          without_lots: 1,
          no_cost_lots: 2,
          no_price_lots: 1,
        },
      })),
    });
    renderWithProviders(<NotSoldCard scope={{}} />);
    const card = await screen.findByRole("region", { name: "Not sold yet" });
    expect(await within(card).findByText(
      "Not in the totals: 20 VTI shares not in a lot (Index Brokerage) · FXA: lots hold more than Index Brokerage reports · 2 lots with no cost · 1 lot with no price",
    )).toBeInTheDocument();
  });

  it("leaves the Account column out on one account's page", async () => {
    mockApi({ "GET /investments/tax/unsold": ok(taxUnsoldOut()) });
    renderWithProviders(<NotSoldCard scope={{ account: "a-1" }} />);
    const table = await screen.findByRole("table", { name: "Not sold yet" });
    expect(within(table).getAllByRole("columnheader").map((h) => h.textContent))
      .toEqual(["Holding", "Cost basis", "Value", "Short-term", "Long-term", "Lots"]);
    expect(within(table).getAllByRole("rowheader").map((h) => h.textContent)).toEqual(["Total"]);
  });

  it("imports the lots of a holding that has none", async () => {
    mockApi({
      "GET /investments/tax/unsold": ok(taxUnsoldOut({
        holdings: [taxHoldingOut({ symbol: "BND", lot_count: 0, lots_cost_basis: null, lots_value: null,
          short_term_gain: null, long_term_gain: null, not_in_lot: "4" })],
      })),
    });
    const { user } = renderWithProviders(<NotSoldCard scope={{}} />);
    await user.click(await screen.findByRole("button", { name: "Import lots" }));
    expect(await screen.findByRole("dialog")).toBeInTheDocument();
  });

  it("pages with Show more, the totals over every page", async () => {
    mockApi({
      "GET /investments/tax/unsold": (init: CallInit) => ok(init.params?.query?.cursor
        ? taxUnsoldOut({ holdings: [taxHoldingOut({ symbol: "BND", position_id: "p-2" })], next_cursor: null })
        : taxUnsoldOut({ next_cursor: "1", total: 2 })),
    });
    const { user } = renderWithProviders(<NotSoldCard scope={{}} />);
    const card = await screen.findByRole("region", { name: "Not sold yet" });
    await user.click(await within(card).findByRole("button", { name: "Show more" }));
    expect(await within(card).findByRole("link", { name: "BND" })).toBeInTheDocument();
    expect(reads().at(-1)).toEqual({ view: "holding", cursor: "1" });
    expect(within(card).queryByRole("button", { name: "Show more" })).not.toBeInTheDocument();
  });

  it("lets the agent be asked about a holding row, a lot and the view's totals", async () => {
    mockApi({
      "GET /investments/tax/unsold": (init: CallInit) => ok(init.params?.query?.view === "lot"
        ? taxUnsoldOut({ view: "lot", holdings: [], lots: [taxLotOut()] })
        : taxUnsoldOut({ holdings: [taxHoldingOut({ account_id: "a-2" })] })),
    });
    const { user } = renderWithProviders(<NotSoldCard scope={{ group: "brokerage" }} year={2025} />);
    const table = await screen.findByRole("table", { name: "Not sold yet" });
    const rows = within(table).getAllByRole("row");
    // A holding row is its own account's, whatever group the page shows.
    expect(picked(rows[1])).toEqual({ kind: "tax_summary", account_id: "a-2", year: 2025, part: "unsold_holding", symbol: "VTI" });
    expect(pickedLabel(rows[1])).toBe("VTI in Index Brokerage · $600.00 · Not sold yet");
    expect(picked(within(table).getByRole("rowheader", { name: "Total" })))
      .toEqual({ kind: "tax_summary", group: "brokerage", year: 2025, part: "unsold_table", view: "holding" });
    await user.click(screen.getByRole("button", { name: "By lot" }));
    const lots = await screen.findByRole("table", { name: "Not sold yet" });
    await within(lots).findByText(/Dec 21, 2025/);
    expect(picked(within(lots).getAllByRole("row")[1])).toEqual({ kind: "lot", account_id: "a-1", symbol: "VTI", lot_id: "lot-1" });
    expect(picked(within(lots).getByRole("rowheader", { name: "Total" }))).toMatchObject({ view: "lot" });
  });
});

const picked = (node: Element) => {
  const element = node.closest<HTMLElement>("[data-agent-pickable]");
  return element ? pickedItem(element)?.anchor : undefined;
};
const pickedLabel = (node: Element) => {
  const element = node.closest<HTMLElement>("[data-agent-pickable]");
  return element ? pickedItem(element)?.label : undefined;
};
