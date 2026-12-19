import { hoverTip } from "../test/tooltip";
import { screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { components } from "../api/schema";
import { apiMock, fail, mockApi, ok } from "../test/api";
import { renderWithProviders } from "../test/render";
import { rowMenuItems } from "../test/rowMenu";
import PositionsPanel, { fmtQuantity } from "./Positions";

/** Choose an item from a position's ⋯ menu (#1498). */
async function choose(user: ReturnType<typeof renderWithProviders>["user"], symbol: string, item: string) {
  await user.click(await screen.findByRole("button", { name: `More actions for ${symbol}` }));
  await user.click(await screen.findByRole("menuitem", { name: item }));
}

type PositionOut = components["schemas"]["PositionOut"];
type LotOut = components["schemas"]["LotOut"];
type LotPageOut = components["schemas"]["LotPageOut"];

// The server's ledger day (#471): a household zone's date, not UTC's or the
// browser's, so the forms must send this one.
const LEDGER_DAY = "2026-11-09";
const CLOCK = { "GET /clock": ok({ ledger_today: LEDGER_DAY, timezone: "America/New_York" }) };

const position = (over: Partial<PositionOut> = {}): PositionOut => ({
  id: "pos-1",
  account_id: "acct-1",
  symbol: "ACME",
  name: null,
  opened_on: "2026-09-01",
  closed_at: null,
  quantity: "412.500000",
  cost_basis: "1000.0000",
  price: "12.340000",
  price_as_of: "2026-10-14",
  price_source: "tiingo",
  market_value: "5090.2500",
  count_source: "events",
  value_out_of_range: false,
  unrealized_gain: "4090.2500",
  stale_price: false,
  events: 1,
  tracks_lots: false,
  open_lots: 0,
  kind: "security",
  ...over,
});

describe("PositionsPanel (#390)", () => {
  it("lists positions, flags an unpriced one, and never shows it as zero", async () => {
    mockApi({
      ...CLOCK,
      "GET /accounts/{account_id}/positions": ok([
        position(),
        position({
          id: "pos-2",
          symbol: "TEST",
          quantity: "3.000000",
          price: null,
          price_as_of: null,
          price_source: null,
          market_value: null,
          unrealized_gain: null,
        }),
      ]),
    });
    renderWithProviders(<PositionsPanel accountId="acct-1" />);
    expect(await screen.findByText("ACME")).toBeInTheDocument();
    expect(screen.getByText("412.5")).toBeInTheDocument();
    expect(screen.getByText("no price")).toBeInTheDocument();
    expect(screen.queryByText("$0.00")).not.toBeInTheDocument();
  });

  it("says to check the share count when the value does not fit, not that the price is missing", async () => {
    mockApi({
      ...CLOCK,
      "GET /accounts/{account_id}/positions": ok([
        position({
          quantity: "1000000000000.000000",
          price: "25000.000000",
          market_value: null,
          value_out_of_range: true,
          unrealized_gain: null,
        }),
      ]),
    });
    renderWithProviders(<PositionsPanel accountId="acct-1" />);
    expect(await screen.findByText("check the share count")).toBeInTheDocument();
    expect(screen.queryByText("no price")).not.toBeInTheDocument();
  });

  it("sends no cost basis unless one is typed; the current one is a hint", async () => {
    // Prefilled, the basis would ride along with a sell-out (refused: 0 shares
    // have no basis) or a backdated count (today's basis on an older date).
    mockApi({
      ...CLOCK,
      "GET /accounts/{account_id}/positions": ok([position()]),
      "POST /positions/{position_id}/events": ok({}),
    });
    const { user } = renderWithProviders(<PositionsPanel accountId="acct-1" />);
    await choose(user, "ACME", "Set quantity…");
    const basis = screen.getByLabelText("Cost basis of ACME (total, optional)");
    expect(basis).toHaveValue("");
    expect(basis).toHaveAttribute("placeholder", "Basis (now 1000)");
    // What an empty basis means is visible help text under the inputs (#1114).
    expect(basis).toHaveAccessibleDescription(
      "The total cost basis of the shares after this count. Left empty, a re-count of the same number of shares keeps the basis, a new count makes it unknown, and 0 shares have none.",
    );
    expect(screen.getByText(/^The total cost basis of the shares after this count\./)).toBeVisible();
    const input = screen.getByLabelText("Quantity of ACME");
    await user.clear(input);
    await user.type(input, "0");
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(apiMock.POST).toHaveBeenCalledWith("/positions/{position_id}/events", {
        params: { path: { position_id: "pos-1" } },
        body: { kind: "set_quantity", occurred_on: LEDGER_DAY, quantity: "0" },
      }),
    );
  });

  it("sends the cost basis the user types", async () => {
    mockApi({
      ...CLOCK,
      "GET /accounts/{account_id}/positions": ok([position()]),
      "POST /positions/{position_id}/events": ok({}),
    });
    const { user } = renderWithProviders(<PositionsPanel accountId="acct-1" />);
    await choose(user, "ACME", "Set quantity…");
    const input = screen.getByLabelText("Quantity of ACME");
    await user.clear(input);
    await user.type(input, "420");
    await user.type(screen.getByLabelText("Cost basis of ACME (total, optional)"), "1100.5");
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(apiMock.POST).toHaveBeenCalledWith("/positions/{position_id}/events", {
        params: { path: { position_id: "pos-1" } },
        body: {
          kind: "set_quantity",
          occurred_on: LEDGER_DAY,
          quantity: "420",
          cost_basis: "1100.5",
        },
      }),
    );
  });

  it("offers Close on a position that holds nothing, and only there", async () => {
    mockApi({
      ...CLOCK,
      "GET /accounts/{account_id}/positions": ok([
        position(),
        position({ id: "pos-0", symbol: "SOLD", quantity: "0.000000", market_value: "0.0000" }),
      ]),
      "PATCH /positions/{position_id}": ok({}),
    });
    const { user } = renderWithProviders(<PositionsPanel accountId="acct-1" />);
    // Close is in the ⋯ menu of a position that holds nothing, only there (#1498).
    await screen.findByRole("button", { name: "More actions for SOLD" });
    expect(await rowMenuItems(user, screen.getByText("ACME").closest("tr")!)).toEqual([
      "Set quantity…",
      "Record buy…",
      "Record split…",
    ]);
    await choose(user, "SOLD", "Close");
    await waitFor(() =>
      expect(apiMock.PATCH).toHaveBeenCalledWith("/positions/{position_id}", {
        params: { path: { position_id: "pos-0" } },
        body: { closed: true },
      }),
    );
  });

  it("opens a form from the ⋯ menu with focus in it, and hands focus back on Cancel (#1498)", async () => {
    mockApi({ ...CLOCK, "GET /accounts/{account_id}/positions": ok([position()]) });
    const { user } = renderWithProviders(<PositionsPanel accountId="acct-1" />);
    const more = await screen.findByRole("button", { name: "More actions for ACME" });
    more.focus();
    await user.keyboard("{Enter}");
    const buy = await screen.findByRole("menuitem", { name: "Record buy…" });
    await user.click(buy);
    await waitFor(() => expect(screen.getByLabelText("Shares bought of ACME")).toHaveFocus());
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "More actions for ACME" })).toHaveFocus());
    // Esc closes the menu, focus back on its button. The focused item's hint
    // is a layer of its own: the first Esc closes it, as any tooltip's does.
    await user.keyboard("{Enter}");
    expect(await screen.findByRole("menuitem", { name: "Set quantity…" })).toBeInTheDocument();
    await user.keyboard("{Escape}{Escape}");
    await waitFor(() => expect(screen.queryByRole("menu")).not.toBeInTheDocument());
    await waitFor(() => expect(screen.getByRole("button", { name: "More actions for ACME" })).toHaveFocus());
  });

  it("records a split: new for old shares, and cash in lieu with its lots", async () => {
    mockApi({
      ...CLOCK,
      "GET /accounts/{account_id}/positions": ok([position({ tracks_lots: true, open_lots: 2 })]),
      "POST /positions/{position_id}/events": ok({}),
    });
    const { user } = renderWithProviders(<PositionsPanel accountId="acct-1" />);
    await choose(user, "ACME", "Record split…");
    const record = screen.getByRole("button", { name: "Record split" });
    expect(record).toBeDisabled(); // a ratio of whole numbers first
    await user.type(screen.getByLabelText("New shares for ACME"), "1");
    const old = screen.getByLabelText("Old shares for ACME");
    await user.clear(old);
    await user.type(old, "10");
    expect(screen.queryByLabelText("Lots the fractional share comes from")).not.toBeInTheDocument();
    await user.type(screen.getByLabelText("Cash in lieu for ACME (optional)"), "4.25");
    await user.selectOptions(screen.getByLabelText("Lots the fractional share comes from"), "hifo");
    await user.click(record);
    await waitFor(() =>
      expect(apiMock.POST).toHaveBeenCalledWith("/positions/{position_id}/events", {
        params: { path: { position_id: "pos-1" } },
        body: {
          kind: "split",
          occurred_on: LEDGER_DAY,
          split_numerator: 1,
          split_denominator: 10,
          cash_in_lieu: "4.25",
          lot_method: "hifo",
        },
      }),
    );
  });

  it("records a plain buy, its cost from the account's cash", async () => {
    mockApi({
      ...CLOCK,
      "GET /accounts/{account_id}/positions": ok([position()]),
      "POST /positions/{position_id}/events": ok({}),
    });
    const { user } = renderWithProviders(<PositionsPanel accountId="acct-1" />);
    await choose(user, "ACME", "Record buy…");
    const record = screen.getByRole("button", { name: "Record buy" });
    expect(record).toBeDisabled();
    await user.type(screen.getByLabelText("Shares bought of ACME"), "4");
    await user.type(screen.getByLabelText("Price per share of ACME"), "25.00");
    await user.type(screen.getByLabelText("Fees for ACME (optional)"), "1");
    const paid = screen.getByLabelText("Paid with cash in this account");
    expect(paid).not.toBeChecked(); // the default: shares from outside, money added
    expect(await hoverTip(paid.closest("label")!)).toHaveTextContent(
      "Untick for shares that came in without this account's cash. They count as money you added.",
    );
    await user.click(paid);
    expect(screen.queryByText("This purchase is lot…")).not.toBeInTheDocument();
    await user.click(record);
    await waitFor(() =>
      expect(apiMock.POST).toHaveBeenCalledWith(
        "/positions/{position_id}/events",
        {
          params: { path: { position_id: "pos-1" } },
          body: {
            kind: "buy",
            occurred_on: LEDGER_DAY,
            quantity: "4",
            price: "25.00",
            fees: "1",
            funded_from: "cash",
          },
        },
      ),
    );
  });

  describe("a buy on a position whose lots were captured (#639)", () => {
    const lot = (over: Partial<LotOut> = {}): LotOut => ({
      id: "lot-1",
      position_id: "pos-1",
      status: "open",
      acquired_on: LEDGER_DAY,
      effective_on: LEDGER_DAY,
      acquisition: "plan_purchase",
      plan: "Plan A",
      plan_source: "capture",
      external_ref: null,
      external_ref_withheld: false,
      ordinal: 1,
      quantity: "4.000000",
      remaining: "4.000000",
      basis_per_share: null,
      cost_basis: null,
      remaining_basis: null,
      basis_source: null,
      origin: "capture",
      opened_by_event_id: null,
      capture_id: "cap-1",
      award_vest_id: null,
      linked_by: null,
      dispositions: 0,
      voided_at: null,
      ...over,
    });
    const page = (lots: LotOut[]): LotPageOut => ({
      lots: lots.map((lot) => ({
        ...lot,
        current_basis_per_share: null,
        opened_quantity: null,
        market_value: null,
        unrealized_gain: null,
        gain_pct: null,
        term: "short",
        long_on: null,
      })),
      position: position(),
      unallocated_value: null,
      lots_total: { quantity: "4.000000", cost_basis: null, market_value: null, unrealized_gain: null },
      total: lots.length,
      next_cursor: null,
      summary: {
        position_id: "pos-1",
        symbol: "ACME",
        quantity: "414.500000",
        tracks_lots: true,
        open_lots: lots.length,
        lots_quantity: "4.000000",
        unallocated_quantity: "410.500000",
        basis_known: "0.0000",
        basis_unknown_quantity: "4.000000",
        cost_basis: null,
        capture: null,
        over_count: "0",
        count_source: "events",
      },
    });
    const tracked = position({ tracks_lots: true, open_lots: 1 });

    it("preselects the one captured lot of that day and links it", async () => {
      mockApi({
        ...CLOCK,
        "GET /accounts/{account_id}/positions": ok([tracked]),
        "GET /positions/{position_id}/lots": ok(
          page([
            lot(),
            lot({
              id: "lot-linked",
              linked_by: {
                event_id: "e",
                occurred_on: LEDGER_DAY,
                transaction_id: null,
              },
            }),
            lot({ id: "lot-other-day", acquired_on: "2026-11-02" }),
          ]),
        ),
        "POST /positions/{position_id}/events": ok({}),
      });
      const { user } = renderWithProviders(
        <PositionsPanel accountId="acct-1" />,
      );
      await choose(user, "ACME", "Record buy…");
      const picker = await screen.findByLabelText("This purchase is lot…");
      expect(picker).toHaveValue("lot-1");
      expect(screen.getAllByRole("option")).toHaveLength(2); // the lot and "A new lot"
      await user.type(screen.getByLabelText("Shares bought of ACME"), "4");
      await user.type(screen.getByLabelText("Price per share of ACME"), "25");
      await user.click(screen.getByRole("button", { name: "Record buy" }));
      await waitFor(() =>
        expect(apiMock.POST).toHaveBeenCalledWith(
          "/positions/{position_id}/events",
          {
            params: { path: { position_id: "pos-1" } },
            body: {
              kind: "buy",
              occurred_on: LEDGER_DAY,
              quantity: "4",
              price: "25",
              funded_from: "none",
              link_lot: "lot-1",
            },
          },
        ),
      );
    });

    it("asks which lot when two captured lots could be the purchase", async () => {
      mockApi({
        ...CLOCK,
        "GET /accounts/{account_id}/positions": ok([tracked]),
        "GET /positions/{position_id}/lots": ok(
          page([lot(), lot({ id: "lot-2", plan: "Plan B" })]),
        ),
        "POST /positions/{position_id}/events": ok({}),
      });
      const { user } = renderWithProviders(
        <PositionsPanel accountId="acct-1" />,
      );
      await choose(user, "ACME", "Record buy…");
      const picker = await screen.findByLabelText("This purchase is lot…");
      expect(picker).toHaveValue("choose");
      expect(screen.getByRole("option", { name: "Choose…" })).toBeDisabled();
      await user.type(screen.getByLabelText("Shares bought of ACME"), "4");
      await user.type(screen.getByLabelText("Price per share of ACME"), "25");
      const record = screen.getByRole("button", { name: "Record buy" });
      expect(record).toBeDisabled(); // nothing chosen: neither a link nor a new lot
      await user.selectOptions(picker, "lot-2");
      expect(record).toBeEnabled();
      await user.click(record);
      await waitFor(() =>
        expect(apiMock.POST).toHaveBeenCalledWith(
          "/positions/{position_id}/events",
          {
            params: { path: { position_id: "pos-1" } },
            body: {
              kind: "buy",
              occurred_on: LEDGER_DAY,
              quantity: "4",
              price: "25",
              funded_from: "none",
              link_lot: "lot-2",
            },
          },
        ),
      );
    });

    it("names a sale before the capture that took shares from no lot", async () => {
      mockApi({
        ...CLOCK,
        "GET /accounts/{account_id}/positions": ok([tracked]),
        "GET /positions/{position_id}/lots": ok(page([lot()])),
        "POST /positions/{position_id}/events": ok({
          event: {},
          position: tracked,
          lot_tracking_started: false,
          unallocated_before_capture: [
            { event_id: "sale-1", occurred_on: "2026-11-05", unallocated_quantity: "1" },
          ],
        }),
      });
      const { user } = renderWithProviders(<PositionsPanel accountId="acct-1" />);
      await choose(user, "ACME", "Record buy…");
      await screen.findByLabelText("This purchase is lot…");
      await user.type(screen.getByLabelText("Shares bought of ACME"), "4");
      await user.type(screen.getByLabelText("Price per share of ACME"), "25");
      await user.click(screen.getByRole("button", { name: "Record buy" }));
      expect(await screen.findByRole("status")).toHaveTextContent(
        "1 sale(s) between this purchase and the capture day",
      );
    });

    it("opens a new lot beside it when that is chosen, and shows a refusal", async () => {
      mockApi({
        ...CLOCK,
        "GET /accounts/{account_id}/positions": ok([tracked]),
        "GET /positions/{position_id}/lots": ok(page([lot()])),
        "POST /positions/{position_id}/events": fail(409, {
          code: "link_not_absorbed",
          message: "no recount on or before that day absorbs its shares",
          day: LEDGER_DAY,
        }),
      });
      const { user } = renderWithProviders(
        <PositionsPanel accountId="acct-1" />,
      );
      await choose(user, "ACME", "Record buy…");
      await user.selectOptions(
        await screen.findByLabelText("This purchase is lot…"),
        "",
      );
      await user.type(screen.getByLabelText("Shares bought of ACME"), "4");
      await user.type(screen.getByLabelText("Price per share of ACME"), "25");
      await user.click(screen.getByRole("button", { name: "Record buy" }));
      await waitFor(() =>
        expect(apiMock.POST).toHaveBeenCalledWith(
          "/positions/{position_id}/events",
          {
            params: { path: { position_id: "pos-1" } },
            body: {
              kind: "buy",
              occurred_on: LEDGER_DAY,
              quantity: "4",
              price: "25",
              funded_from: "none",
            },
          },
        ),
      );
      expect(
        await screen.findByText(
          "no recount on or before that day absorbs its shares",
        ),
      ).toBeInTheDocument();
    });
  });

  it("offers no split on a position that holds nothing", async () => {
    mockApi({
      ...CLOCK,
      "GET /accounts/{account_id}/positions": ok([
        position({ id: "pos-0", symbol: "SOLD", quantity: "0.000000", market_value: "0.0000" }),
      ]),
    });
    const { user } = renderWithProviders(<PositionsPanel accountId="acct-1" />);
    await screen.findByRole("button", { name: "More actions for SOLD" });
    expect(await rowMenuItems(user, screen.getByText("SOLD").closest("tr")!)).toEqual([
      "Set quantity…",
      "Record buy…",
      "Close",
    ]);
  });

  it("adds a position and shows the server's refusal", async () => {
    mockApi({
      ...CLOCK,
      "GET /accounts/{account_id}/positions": ok([]),
      "GET /prices/symbols": ok([]),
      "POST /accounts/{account_id}/positions": fail(
        409,
        "assets.broker already has an open ACME position; record an event on it",
      ),
    });
    const { user } = renderWithProviders(<PositionsPanel accountId="acct-1" />);
    expect(await screen.findByText(/No positions yet/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "+ position" }));
    await user.type(screen.getByLabelText("Symbol"), "acme");
    await user.type(screen.getByLabelText("Quantity"), "10");
    await user.type(screen.getByLabelText("Cost basis (total, optional)"), "250.00");
    await user.click(screen.getByRole("button", { name: "Add" }));
    expect(await screen.findByText(/already has an open ACME position/)).toBeInTheDocument();
    expect(apiMock.POST).toHaveBeenCalledWith("/accounts/{account_id}/positions", {
      params: { path: { account_id: "acct-1" } },
      body: { symbol: "acme", quantity: "10", as_of: LEDGER_DAY, cost_basis: "250.00" },
    });
  });
});

describe("fmtQuantity", () => {
  it("drops trailing zeros without going through a float", () => {
    expect(fmtQuantity("412.500000")).toBe("412.5");
    expect(fmtQuantity("100.000000")).toBe("100");
    expect(fmtQuantity("1234567890123.123456")).toBe("1234567890123.123456");
    expect(fmtQuantity(null)).toBe("—");
  });
  it("trims the API's ten places (#1211) and keeps a stock's short figures short", () => {
    expect(fmtQuantity("0.1234567800")).toBe("0.12345678");
    expect(fmtQuantity("10.0000000000")).toBe("10");
    expect(fmtQuantity("0.0000000001")).toBe("0.0000000001");
    expect(fmtQuantity("0.0000000000")).toBe("0");
    expect(fmtQuantity("412.5000000000")).toBe("412.5");
    expect(fmtQuantity("12.3400000000")).toBe("12.34");
    expect(fmtQuantity("-1.5000000000")).toBe("-1.5");
  });
  it("writes a figure in exponent notation out in plain digits (#1211)", () => {
    expect(fmtQuantity("0E-10")).toBe("0");
    expect(fmtQuantity("-0E-10")).toBe("0");
    expect(fmtQuantity("1E-10")).toBe("0.0000000001");
    expect(fmtQuantity("1.000E-7")).toBe("0.0000001");
    expect(fmtQuantity("1.5E+3")).toBe("1500");
    expect(fmtQuantity("-2.5E-8")).toBe("-0.000000025");
  });
});

describe("crypto positions (#1211)", () => {
  const COIN = { symbol: "BTC-USD", skip_providers: false, aliases: {}, kind: "crypto" };

  it("marks a crypto position and shows its quantity and price trimmed", async () => {
    mockApi({
      ...CLOCK,
      "GET /accounts/{account_id}/positions": ok([
        position(),
        position({
          id: "pos-2",
          symbol: "BTC-USD",
          kind: "crypto",
          quantity: "0.1234567800",
          price: "97123.4500000000",
          price_source: "coinbase",
          market_value: "11990.5100",
        }),
      ]),
    });
    renderWithProviders(<PositionsPanel accountId="acct-1" />);
    const coin = (await screen.findByText("BTC-USD")).closest("tr")!;
    expect(within(coin).getByText("crypto")).toBeInTheDocument();
    expect(within(coin).getByText("0.12345678")).toBeInTheDocument();
    expect(within(coin).getByText("97123.45")).toBeInTheDocument();
    const stock = screen.getByText("ACME").closest("tr")!;
    expect(within(stock).queryByText("crypto")).not.toBeInTheDocument();
  });

  it("adds a holding as a stock or fund by default, sending no type", async () => {
    mockApi({
      ...CLOCK,
      "GET /accounts/{account_id}/positions": ok([]),
      "GET /prices/symbols": ok([COIN]),
      "POST /accounts/{account_id}/positions": ok(position()),
    });
    const { user } = renderWithProviders(<PositionsPanel accountId="acct-1" />);
    await user.click(await screen.findByRole("button", { name: "+ position" }));
    const type = screen.getByLabelText("Type");
    expect(type).toHaveValue("security");
    expect(within(type).getAllByRole("option").map((o) => o.textContent)).toEqual(["Stock or fund", "Crypto"]);
    await user.type(screen.getByLabelText("Symbol"), "ACME");
    await user.type(screen.getByLabelText("Quantity"), "10");
    await user.click(screen.getByRole("button", { name: "Add" }));
    await waitFor(() =>
      expect(apiMock.POST).toHaveBeenCalledWith("/accounts/{account_id}/positions", {
        params: { path: { account_id: "acct-1" } },
        body: { symbol: "ACME", quantity: "10", as_of: LEDGER_DAY },
      }),
    );
  });

  it("adds a coin as crypto, with ten places", async () => {
    mockApi({
      ...CLOCK,
      "GET /accounts/{account_id}/positions": ok([]),
      "GET /prices/symbols": ok([]),
      "POST /accounts/{account_id}/positions": ok(position()),
    });
    const { user } = renderWithProviders(<PositionsPanel accountId="acct-1" />);
    await user.click(await screen.findByRole("button", { name: "+ position" }));
    await user.type(screen.getByLabelText("Symbol"), "BAT");
    await user.selectOptions(screen.getByLabelText("Type"), "crypto");
    await user.type(screen.getByLabelText("Quantity"), "1234.1234567891");
    await user.click(screen.getByRole("button", { name: "Add" }));
    await waitFor(() =>
      expect(apiMock.POST).toHaveBeenCalledWith("/accounts/{account_id}/positions", {
        params: { path: { account_id: "acct-1" } },
        body: { symbol: "BAT", quantity: "1234.1234567891", as_of: LEDGER_DAY, kind: "crypto" },
      }),
    );
  });

  it("says when the symbol is already crypto, and leaves its type alone", async () => {
    mockApi({
      ...CLOCK,
      "GET /accounts/{account_id}/positions": ok([]),
      "GET /prices/symbols": ok([COIN]),
      "POST /accounts/{account_id}/positions": ok(position()),
    });
    const { user } = renderWithProviders(<PositionsPanel accountId="acct-1" />);
    await user.click(await screen.findByRole("button", { name: "+ position" }));
    await user.type(screen.getByLabelText("Symbol"), "btc-usd");
    expect(await screen.findByText("BTC-USD is already crypto, priced from Coinbase.")).toBeInTheDocument();
    expect(screen.getByLabelText("Type")).toHaveValue("crypto");
    await user.type(screen.getByLabelText("Quantity"), "0.5");
    await user.click(screen.getByRole("button", { name: "Add" }));
    await waitFor(() =>
      expect(apiMock.POST).toHaveBeenCalledWith("/accounts/{account_id}/positions", {
        params: { path: { account_id: "acct-1" } },
        body: { symbol: "btc-usd", quantity: "0.5", as_of: LEDGER_DAY },
      }),
    );
  });

  it("warns that adding a crypto symbol as a stock or fund changes it everywhere", async () => {
    mockApi({
      ...CLOCK,
      "GET /accounts/{account_id}/positions": ok([]),
      "GET /prices/symbols": ok([COIN]),
    });
    const { user } = renderWithProviders(<PositionsPanel accountId="acct-1" />);
    await user.click(await screen.findByRole("button", { name: "+ position" }));
    await user.type(screen.getByLabelText("Symbol"), "BTC-USD");
    await user.selectOptions(await screen.findByLabelText("Type"), "security");
    expect(screen.getByText(/makes it one for every account that holds it/)).toBeInTheDocument();
  });
});
