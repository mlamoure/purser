import { useState } from "react";
import { cleanup, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { apiMock, fail, mockApi, ok } from "../../test/api";
import { renderWithProviders } from "../../test/render";
import { pickedItem } from "../../agent-ui/Pickable";
import { taxLotOut, taxSaleOut, taxSalesOut, taxSummaryOut, taxUnsoldOut } from "../../test/fixtures";
import type { TaxScope } from "../../lib/tax";
import { TaxTab } from "./Tax";

/** The tab with its year held here, as the pages hold it in the address. */
function Harness({ scope = {}, onYear }: { scope?: TaxScope; onYear?: (year: number) => void }) {
  const [year, setYear] = useState<number | undefined>(undefined);
  return <TaxTab scope={scope} year={year} onYear={(next) => { setYear(next); onYear?.(next); }} />;
}

const reads = (path: string) =>
  apiMock.GET.mock.calls.filter(([p]) => p === path).map(([, init]) => init?.params?.query);

let restoreModal: () => void;

beforeEach(() => {
  // Not sold yet is its own card and read (NotSold.test.tsx covers it).
  mockApi({ "GET /investments/tax/unsold": ok(taxUnsoldOut()) });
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
  vi.restoreAllMocks();
});

describe("Tax tab (#1346)", () => {
  it("draws the four tiles, the accounts left out and the lots turning long-term", async () => {
    mockApi({ "GET /investments/tax": ok(taxSummaryOut()), "GET /investments/tax/sales": ok(taxSalesOut()) });
    renderWithProviders(<Harness scope={{ group: "brokerage" }} />);
    const tiles = await screen.findByRole("region", { name: "Tax figures" });
    expect(tiles).toHaveTextContent("Sold in 2026+$250.00short-term +$50.00 · long-term +$200.00");
    expect(tiles).toHaveTextContent("Not sold yet-$80.00short-term +$120.00 · long-term -$200.00");
    expect(tiles).toHaveTextContent("Dividends and interest in 2026$46.00dividends $40.00 · interest $6.00");
    expect(tiles).toHaveTextContent("Losses you could use-$200.001 lot is worth less than cost");
    // A line breaks only between its parts.
    expect(within(tiles).getByText("short-term +$50.00")).toHaveClass("whitespace-nowrap");
    expect(within(tiles).getByText("dividends $40.00")).toHaveClass("whitespace-nowrap");
    expect(screen.getByText("Left out: Roth IRA (tax-free)")).toBeInTheDocument();
    const soon = screen.getByRole("region", { name: "Turning long-term soon" });
    expect(within(soon).getByRole("link", { name: "VTI" })).toHaveAttribute("href", "/accounts/a-1/holdings/VTI");
    expect(soon).toHaveTextContent("long-term from Dec 22, 2026 · in 32 days");
    expect(reads("/investments/tax")).toEqual([{ group: "brokerage" }]);
  });

  it("says when a tile leaves sales or rows out, in its one line", async () => {
    mockApi({
      "GET /investments/tax": ok(taxSummaryOut({
        sold: { gain: "60.0000", short_term_gain: "0", long_term_gain: "0", unknown_term_gain: "60.0000",
          sales: 2, without_gain: 1, without_term: 1 },
        income: { total: "0", dividends: "0", interest: "0", uncategorized_rows: 2 },
        losses: { gain: "0", short_term_gain: "0", long_term_gain: "0", lots: 0 },
        turning_long: [],
      })),
      "GET /investments/tax/sales": ok(taxSalesOut()),
    });
    renderWithProviders(<Harness />);
    const tiles = await screen.findByRole("region", { name: "Tax figures" });
    expect(tiles).toHaveTextContent("1 lot with no term · 1 lot without a gain");
    expect(tiles).toHaveTextContent("2 uncategorized rows not counted");
    expect(tiles).toHaveTextContent("no lot is worth less than cost");
    expect(screen.queryByRole("region", { name: "Turning long-term soon" })).not.toBeInTheDocument();
  });

  it("lists the year's sales with totals by term and the one line about tax", async () => {
    mockApi({ "GET /investments/tax": ok(taxSummaryOut()), "GET /investments/tax/sales": ok(taxSalesOut()) });
    renderWithProviders(<Harness />);
    const card = await screen.findByRole("region", { name: "Sold in 2026" });
    const table = await within(card).findByRole("table", { name: "Sold in 2026" });
    const headers = within(table).getAllByRole("columnheader").map((h) => h.textContent);
    expect(headers).toEqual(["Sold", "Holding", "Account", "Shares", "Proceeds", "Cost basis", "Gain", "Term", "Bought"]);
    const rows = within(table).getAllByRole("row");
    expect(rows[1]).toHaveTextContent("Jun 1, 2026VTIIndex Brokerage5$150.00$50.00+$100.00LongMar 1, 2024");
    expect(rows.at(-2)).toHaveTextContent("Short-term$120.00$70.00+$50.00");
    expect(rows.at(-1)).toHaveTextContent("Long-term$150.00$50.00+$100.00");
    expect(within(table).getAllByRole("rowheader").map((h) => h.textContent)).toEqual(["Short-term", "Long-term"]);
    expect(card).toHaveTextContent("Purser estimates no tax. File from your broker's 1099-B.");
  });

  it("leaves the Account column out on one account's page", async () => {
    mockApi({ "GET /investments/tax": ok(taxSummaryOut()), "GET /investments/tax/sales": ok(taxSalesOut()) });
    renderWithProviders(<Harness scope={{ account: "a-1" }} />);
    const table = await screen.findByRole("table", { name: "Sold in 2026" });
    expect(within(table).getAllByRole("columnheader").map((h) => h.textContent))
      .toEqual(["Sold", "Holding", "Shares", "Proceeds", "Cost basis", "Gain", "Term", "Bought"]);
    expect(within(table).getAllByRole("row")[1]).toHaveTextContent("Jun 1, 2026VTI5$150.00");
  });

  it("shows the wash-sale column, an average cost and the sales with no term", async () => {
    const sales = taxSalesOut({
      rows: [
        taxSaleOut({ wash_sale_adjustment: "12.5000", origin: "capture", cost_source: "broker" }),
        taxSaleOut({ id: "e-9", disposition_id: null, lot_id: null, term: null, acquired_on: null,
          cost_source: "average", proceeds: "100.00", cost_basis: "40.0000", realized_gain: "60.0000" }),
      ],
    });
    sales.totals.long.wash_sale_adjustment = "12.5000";
    sales.totals.unknown = { ...sales.totals.unknown, rows: 1, quantity: "5", proceeds: "100.00", cost_basis: "40.0000",
      realized_gain: "60.0000" };
    mockApi({ "GET /investments/tax": ok(taxSummaryOut()), "GET /investments/tax/sales": ok(sales) });
    renderWithProviders(<Harness />);
    const table = await screen.findByRole("table", { name: "Sold in 2026" });
    expect(within(table).getByRole("columnheader", { name: "Wash sale" })).toBeInTheDocument();
    const rows = within(table).getAllByRole("row");
    expect(rows[1]).toHaveTextContent("$12.50");
    expect(rows[2]).toHaveTextContent("$40.00average cost+$60.00—");
    expect(rows.at(-1)).toHaveTextContent("No term$100.00$40.00+$60.00");
  });

  it("says nothing was sold, and when each feed account's lots were imported", async () => {
    mockApi({
      "GET /investments/tax": ok(taxSummaryOut()),
      "GET /investments/tax/sales": ok(taxSalesOut({
        rows: [], total: 0,
        feed_accounts: [
          { account_id: "a-1", name: "Index Brokerage", lots_as_of: "2026-12-01" },
          { account_id: "a-2", name: "Second Brokerage", lots_as_of: null },
        ],
      })),
    });
    const { user } = renderWithProviders(<Harness />);
    const card = await screen.findByRole("region", { name: "Sold in 2026" });
    expect(await within(card).findByText("Nothing was sold in a taxable account in 2026.")).toBeInTheDocument();
    const lines = within(card).getByRole("list", { name: "Lots from the broker" });
    expect(lines).toHaveTextContent("Index Brokerage: lots imported from the broker as of Dec 1, 2026");
    expect(lines).toHaveTextContent("Second Brokerage: no lots imported from the broker");
    await user.click(within(lines).getAllByRole("button", { name: "Import lots" })[1]);
    expect(await screen.findByRole("dialog")).toBeInTheDocument();
  });

  it("reads another year from the chips", async () => {
    mockApi({
      "GET /investments/tax": (init) => ok(taxSummaryOut({ year: Number(init.params?.query?.year ?? 2026) })),
      "GET /investments/tax/sales": (init) => ok(taxSalesOut({ year: Number(init.params?.query?.year ?? 2026) })),
    });
    const onYear = vi.fn();
    const { user } = renderWithProviders(<Harness onYear={onYear} />);
    await screen.findByRole("region", { name: "Tax figures" });
    await user.click(screen.getByRole("button", { name: "2025" }));
    expect(onYear).toHaveBeenCalledWith(2025);
    expect(await screen.findByRole("region", { name: "Sold in 2025" })).toBeInTheDocument();
    expect(reads("/investments/tax").at(-1)).toEqual({ year: 2025 });
    expect(reads("/investments/tax/sales").at(-1)).toEqual({ year: 2025 });
  });

  it("shows only the accounts left out when none is taxable", async () => {
    mockApi({
      "GET /investments/tax": ok(taxSummaryOut({
        accounts: [],
        left_out: [
          { account_id: "a-8", name: "401(k)", tax_treatment: "tax_deferred" },
          { account_id: "a-9", name: "Roth IRA", tax_treatment: "tax_free" },
        ],
      })),
    });
    renderWithProviders(<Harness scope={{ group: "retirement" }} />);
    expect(await screen.findByRole("heading", { name: "No taxable accounts" })).toBeInTheDocument();
    expect(screen.getByText("Left out: 401(k) (tax-deferred) · Roth IRA (tax-free)")).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Tax figures" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Export CSV" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "What if I sell…" })).not.toBeInTheDocument();
    expect(reads("/investments/tax/sales")).toEqual([]);
  });

  it("opens What if I sell beside Export CSV, for the tab's scope (#1347)", async () => {
    mockApi({
      "GET /investments/tax": ok(taxSummaryOut()),
      "GET /investments/tax/sales": ok(taxSalesOut()),
      "GET /accounts/{account_id}": ok({ id: "a-1", lot_method: "fifo" }),
      "POST /positions/{position_id}/sell-estimate": fail(422, { code: "no_lots", message: "no lots" }),
    });
    const { user } = renderWithProviders(<Harness scope={{ account: "a-1" }} />);
    const opener = await screen.findByRole("button", { name: "What if I sell…" });
    await user.click(opener);
    const dialog = await screen.findByRole("dialog", { name: "What if I sell" });
    await within(dialog).findByRole("button", { name: "VTI · Index Brokerage" });
    expect(reads("/investments/tax/unsold")).toContainEqual({ account: "a-1", view: "holding" });
    await user.click(within(dialog).getByRole("button", { name: /Close/ }));
    expect(screen.queryByRole("dialog", { name: "What if I sell" })).not.toBeInTheDocument();
    expect(opener).toHaveFocus();
  });

  it("shows eight lots turning long-term, then all of them", async () => {
    const lots = Array.from({ length: 10 }, (_, i) => taxLotOut({ lot_id: `l-${i}`, symbol: `S${i}` }));
    mockApi({
      "GET /investments/tax": ok(taxSummaryOut({ turning_long: lots })),
      "GET /investments/tax/sales": ok(taxSalesOut()),
    });
    const { user } = renderWithProviders(<Harness />);
    const soon = await screen.findByRole("region", { name: "Turning long-term soon" });
    expect(within(soon).getAllByRole("listitem")).toHaveLength(8);
    await user.click(within(soon).getByRole("button", { name: "Show all 10" }));
    expect(within(soon).getAllByRole("listitem")).toHaveLength(10);
  });

  it("pages the sales with Show more", async () => {
    mockApi({
      "GET /investments/tax": ok(taxSummaryOut()),
      "GET /investments/tax/sales": (init) => ok(init.params?.query?.cursor
        ? taxSalesOut({ rows: [taxSaleOut({ id: "d-3", symbol: "BND" })], next_cursor: null })
        : taxSalesOut({ next_cursor: "2" })),
    });
    const { user } = renderWithProviders(<Harness />);
    const card = await screen.findByRole("region", { name: "Sold in 2026" });
    await user.click(await within(card).findByRole("button", { name: "Show more" }));
    expect(await within(card).findByRole("link", { name: "BND" })).toBeInTheDocument();
    expect(reads("/investments/tax/sales").at(-1)).toEqual({ year: 2026, cursor: "2" });
    expect(within(card).queryByRole("button", { name: "Show more" })).not.toBeInTheDocument();
  });

  it("downloads the year's CSV, and says when it cannot", async () => {
    const createUrl = vi.fn(() => "blob:sales");
    Object.defineProperty(URL, "createObjectURL", { configurable: true, value: createUrl });
    Object.defineProperty(URL, "revokeObjectURL", { configurable: true, value: vi.fn() });
    const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
    let answer = ok(new Blob(["(a) Description of property\r\n"], { type: "text/csv" }));
    mockApi({
      "GET /investments/tax": ok(taxSummaryOut()),
      "GET /investments/tax/sales": ok(taxSalesOut()),
      "GET /investments/tax/sales.csv": () => answer,
    });
    const { user } = renderWithProviders(<Harness />);
    await user.click(await screen.findByRole("button", { name: "Export CSV" }));
    await waitFor(() => expect(click).toHaveBeenCalled());
    const [, init] = apiMock.GET.mock.calls.find(([path]) => path === "/investments/tax/sales.csv")!;
    expect(init).toMatchObject({ params: { query: { year: 2026 } }, parseAs: "blob" });
    expect(createUrl).toHaveBeenCalled();
    answer = fail(422, "this export is made of single amounts");
    await user.click(screen.getByRole("button", { name: "Export CSV" }));
    expect(await screen.findByText(/Could not export the sales: this export is made of single amounts/)).toBeInTheDocument();
  });

  it("lets the agent be asked about each tile, the tab, the soon lots and each sale with its year", async () => {
    mockApi({
      "GET /investments/tax": (init) => ok(taxSummaryOut({ year: Number(init.params?.query?.year ?? 2026) })),
      "GET /investments/tax/sales": (init) => ok(taxSalesOut({
        year: Number(init.params?.query?.year ?? 2026),
        rows: [taxSaleOut(), taxSaleOut({ id: "e-9", disposition_id: null, event_id: "e-9", term: null })],
      })),
    });
    const { user } = renderWithProviders(<Harness scope={{ group: "brokerage" }} />);
    const tiles = await screen.findByRole("region", { name: "Tax figures" });
    expect(picked(tiles)).toEqual({ kind: "tax_summary", group: "brokerage", year: 2026 });
    const tile = (label: string) => within(tiles).getByText(label);
    expect(picked(tile("Sold in 2026"))).toEqual({ kind: "tax_summary", group: "brokerage", year: 2026, part: "sold" });
    expect(pickedLabel(tile("Sold in 2026"))).toBe("Sold in 2026 · +$250.00");
    expect(picked(tile("Not sold yet"))).toMatchObject({ part: "unsold" });
    expect(picked(tile("Dividends and interest in 2026"))).toMatchObject({ part: "income" });
    expect(picked(tile("Losses you could use"))).toMatchObject({ part: "losses" });
    const soon = screen.getByRole("region", { name: "Turning long-term soon" });
    expect(picked(soon)).toMatchObject({ kind: "tax_summary", part: "turning_long" });
    // A soon row is the lot itself.
    expect(picked(within(soon).getByRole("link", { name: "VTI" })))
      .toEqual({ kind: "lot", account_id: "a-1", symbol: "VTI", lot_id: "lot-1" });
    const table = await screen.findByRole("table", { name: "Sold in 2026" });
    const rows = within(table).getAllByRole("row");
    expect(picked(rows[1])).toEqual({ kind: "sale", disposition_id: "d-1", year: 2026 });
    expect(pickedLabel(rows[1])).toBe("5 VTI sold Jun 1, 2026 · +$100.00");
    expect(picked(rows[2])).toEqual({ kind: "sale", event_id: "e-9", year: 2026 });
    expect(picked(within(table).getByRole("rowheader", { name: "Long-term" })))
      .toEqual({ kind: "tax_summary", group: "brokerage", year: 2026, part: "sold_table" });
    // Another year rides with every pick.
    await user.click(screen.getByRole("button", { name: "2025" }));
    const later = await screen.findByRole("table", { name: "Sold in 2025" });
    expect(picked(within(later).getAllByRole("row")[1])).toMatchObject({ year: 2025 });
    await waitFor(() => expect(picked(screen.getByRole("region", { name: "Tax figures" }))).toMatchObject({ year: 2025 }));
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
