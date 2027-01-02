import { cleanup, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AgentProvider } from "../../agent-ui/AgentProvider";
import { createMockAgentUi } from "../../agent-ui/testClient";
import { apiMock, fail, mockApi, ok, type CallInit } from "../../test/api";
import { renderWithProviders } from "../../test/render";
import { taxHoldingOut, taxUnsoldOut } from "../../test/fixtures";
import type { SellEstimate } from "../../lib/tax";
import { SellEstimateDialog } from "./SellEstimate";

/** POST /positions/{id}/sell-estimate (synthetic): 15 of 20 VTI by first
 * in, a long lot and a short one. */
const estimate = (over: Partial<SellEstimate> = {}): SellEstimate => ({
  position_id: "p-1",
  account_id: "a-1",
  account_name: "Index Brokerage",
  holdings_source: "manual",
  symbol: "VTI",
  as_of: "2026-11-20",
  method: "fifo",
  quantity: "15",
  estimated: "15",
  beyond_lots: "0",
  count: "20.0000000000",
  lot_shares: "20.0000000000",
  not_in_lot: "0",
  from_tomorrow: "0",
  lots_only: false,
  price: "30.0000000000",
  price_as_of: "2026-11-19",
  reason: null,
  proceeds: "450.00",
  cost_basis: "200.0000",
  gain: "250.0000",
  terms: {
    short: { quantity: "5", proceeds: "150.0000", cost_basis: "100.0000", gain: "50.0000" },
    long: { quantity: "10", proceeds: "300.0000", cost_basis: "100.0000", gain: "200.0000" },
  },
  unallocated: null,
  no_basis_lots: 0,
  lots: [
    { lot_id: "lot-1", acquired_on: "2024-09-01", long_from: "2025-09-02", plan: "Plan A", lot_quantity_left: "10",
      quantity: "10", cost_basis: "100.0000", proceeds: "300.0000", gain: "200.0000", term: "long" },
    { lot_id: "lot-2", acquired_on: "2026-08-10", long_from: "2027-08-11", plan: null, lot_quantity_left: "10",
      quantity: "5", cost_basis: "100.0000", proceeds: "150.0000", gain: "50.0000", term: "short" },
  ],
  ...over,
});

const posts = () => apiMock.POST.mock.calls
  .filter(([path]) => path === "/positions/{position_id}/sell-estimate")
  .map(([, init]) => (init as CallInit).body);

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
  mockApi({
    "GET /investments/tax/unsold": ok(taxUnsoldOut()),
    "GET /accounts/{account_id}": ok({ id: "a-1", lot_method: "fifo" }),
    "POST /positions/{position_id}/sell-estimate": (init: CallInit) =>
      ok(estimate({ quantity: String((init.body as { quantity: string }).quantity) })),
  });
});

afterEach(() => {
  cleanup();
  restoreModal();
  vi.restoreAllMocks();
});

describe("What if I sell (#1347)", () => {
  it("asks with the holding's whole count first, then estimates the shares in lots", async () => {
    renderWithProviders(<SellEstimateDialog scope={{}} onClose={() => {}} />);
    const dialog = await screen.findByRole("dialog", { name: "What if I sell" });
    expect(await within(dialog).findByRole("button", { name: "VTI · Index Brokerage" })).toHaveAttribute("aria-pressed", "true");
    // The field is there at once; the first answer fills it.
    const shares = await within(dialog).findByLabelText("Shares");
    await vi.waitFor(() => expect(shares).toHaveValue("20"));
    const tiles = await within(dialog).findByRole("region", { name: "Estimate" });
    expect(tiles).toHaveTextContent("Proceeds$450.00at $30.00 a share");
    expect(tiles).toHaveTextContent("Short-term gain+$50.00");
    expect(tiles).toHaveTextContent("Long-term gain+$200.00");
    const table = within(dialog).getByRole("table", { name: "Lots it uses" });
    const rows = within(table).getAllByRole("row");
    expect(rows[1]).toHaveTextContent("Sep 1, 2024 · Plan A10 of 10+$200.00Long");
    expect(rows[2]).toHaveTextContent("Aug 10, 20265 of 10+$50.00Short · long from Aug 11, 2027");
    expect(dialog).toHaveTextContent("An estimate at the latest price. It records nothing and does not work out tax.");
    expect(posts()[0]).toEqual({ quantity: "20", method: "fifo" });
    expect(posts()).toContainEqual({ quantity: "20", method: "fifo" });
  });

  it("starts at the account's method and changes it", async () => {
    mockApi({ "GET /accounts/{account_id}": ok({ id: "a-1", lot_method: "hifo" }) });
    const { user } = renderWithProviders(<SellEstimateDialog scope={{}} onClose={() => {}} />);
    const dialog = await screen.findByRole("dialog", { name: "What if I sell" });
    const way = await within(dialog).findByRole("group", { name: "Which shares" });
    await vi.waitFor(() => expect(within(way).getByRole("button", { name: "Highest cost" })).toHaveAttribute("aria-pressed", "true"));
    await vi.waitFor(() => expect(posts()).toContainEqual({ quantity: "20", method: "hifo" }));
    await user.click(within(way).getByRole("button", { name: "Last bought" }));
    await vi.waitFor(() => expect(posts()).toContainEqual({ quantity: "20", method: "lifo" }));
  });

  it("names the shares outside every lot whatever the quantity", async () => {
    mockApi({
      "POST /positions/{position_id}/sell-estimate": ok(estimate({
        count: "120", lot_shares: "80", not_in_lot: "40", lots_only: true, beyond_lots: "0",
      })),
    });
    renderWithProviders(<SellEstimateDialog scope={{}} onClose={() => {}} />);
    const dialog = await screen.findByRole("dialog", { name: "What if I sell" });
    expect(await within(dialog).findByText(
      "40 of 120 VTI shares are not in a lot. This estimate draws on lots only; a sale recorded in Purser names which shares it sells.",
    )).toBeInTheDocument();
  });

  it("says what it leaves out: shares beyond the lots, lots captured today, no close, no cost, a feed account", async () => {
    mockApi({
      "POST /positions/{position_id}/sell-estimate": ok(estimate({
        beyond_lots: "3", lot_shares: "20", from_tomorrow: "5", holdings_source: "feed",
        reason: "no_price", price: null, proceeds: null, gain: null, cost_basis: null, terms: null, no_basis_lots: 1,
      })),
    });
    renderWithProviders(<SellEstimateDialog scope={{}} onClose={() => {}} />);
    const dialog = await screen.findByRole("dialog", { name: "What if I sell" });
    expect(await within(dialog).findByText("Only 20 shares are in lots. The estimate covers those.")).toBeInTheDocument();
    expect(within(dialog).getByText("5 shares are in lots captured today; a sale can draw on them from tomorrow.")).toBeInTheDocument();
    expect(within(dialog).getByText("Your broker's own lot method decides which shares a sale uses.")).toBeInTheDocument();
    expect(within(dialog).getByText("No close yet: no proceeds or gain.")).toBeInTheDocument();
    expect(within(dialog).getByText("1 lot has no cost: left out of the gains.")).toBeInTheDocument();
    expect(within(dialog).getByRole("region", { name: "Estimate" })).toHaveTextContent("Proceeds—Short-term gain—Long-term gain—");
  });

  it("estimates the lots named, the shares not in a lot among them", async () => {
    mockApi({
      "GET /positions/{position_id}/lots": ok({
        lots: [{ id: "lot-1", acquired_on: "2024-09-01", plan: null, remaining: "10" }],
      }),
      "POST /positions/{position_id}/sell-estimate": (init: CallInit) => ok(estimate({
        not_in_lot: "4", lots_only: true,
        ...((init.body as { lots?: unknown }).lots
          ? { method: "specific", lots: [], unallocated: { quantity: "3", proceeds: "90.00" } }
          : {}),
      })),
    });
    const { user } = renderWithProviders(<SellEstimateDialog scope={{}} onClose={() => {}} />);
    const dialog = await screen.findByRole("dialog", { name: "What if I sell" });
    const shares = await within(dialog).findByLabelText("Shares");
    await vi.waitFor(() => expect(shares).toHaveValue("20"));
    await user.clear(shares);
    await user.type(shares, "5");
    await user.click(within(dialog).getByRole("button", { name: "Choose lots" }));
    await user.type(await within(dialog).findByLabelText("Shares from Sep 1, 2024"), "2");
    await user.type(within(dialog).getByLabelText("Shares from Not in a lot"), "3");
    await vi.waitFor(() => expect(posts()).toContainEqual({
      quantity: "5", lots: [{ lot_id: "lot-1", quantity: "2" }, { lot_id: "unallocated", quantity: "3" }],
    }));
    const table = await within(dialog).findByRole("table", { name: "Lots it uses" });
    expect(table).toHaveTextContent("Not in a lot3gain unknown");
    // The lots named carry their own shares: no "draws on lots only" line.
    expect(within(dialog).queryByText(/draws on lots only/)).toBeNull();
  });

  it("shows a refusal's sentence in place of the result", async () => {
    mockApi({
      "POST /positions/{position_id}/sell-estimate": (init: CallInit) =>
        (init.body as { quantity: string }).quantity === "99"
          ? fail(422, { code: "more_than_held", message: "the account holds 20 shares of VTI; the sale is 99" })
          : ok(estimate()),
    });
    const { user } = renderWithProviders(<SellEstimateDialog scope={{}} onClose={() => {}} />);
    const dialog = await screen.findByRole("dialog", { name: "What if I sell" });
    const shares = await within(dialog).findByLabelText("Shares");
    await vi.waitFor(() => expect(shares).toHaveValue("20"));
    await user.clear(shares);
    await user.type(shares, "99");
    expect(await within(dialog).findByText("the account holds 20 shares of VTI; the sale is 99")).toBeInTheDocument();
    expect(within(dialog).queryByRole("region", { name: "Estimate" })).toBeNull();
  });

  it("offers Import lots for a holding with no lots, and no estimate", async () => {
    mockApi({
      "GET /investments/tax/unsold": ok(taxUnsoldOut({
        holdings: [taxHoldingOut({ symbol: "BND", position_id: null, lot_count: 0, not_in_lot: "20" })],
      })),
    });
    renderWithProviders(<SellEstimateDialog scope={{}} onClose={() => {}} />);
    const dialog = await screen.findByRole("dialog", { name: "What if I sell" });
    expect(await within(dialog).findByRole("button", { name: "BND · Index Brokerage" })).toBeDisabled();
    expect(within(dialog).getByText(/No lots/)).toBeInTheDocument();
    expect(within(dialog).getByRole("button", { name: "Import lots" })).toBeInTheDocument();
    expect(posts()).toEqual([]);
  });

  it("fills in the symbol of the holding whose Import lots button was clicked", async () => {
    mockApi({
      "GET /investments/tax/unsold": ok(taxUnsoldOut({
        holdings: [
          taxHoldingOut({ symbol: "FUNDA", position_id: null, lot_count: 0, not_in_lot: "20" }),
          taxHoldingOut({ symbol: "FUNDB", position_id: null, lot_count: 0, not_in_lot: "20" }),
        ],
      })),
      "POST /accounts/{account_id}/lot-imports": fail(422, {
        code: "columns_not_found", missing: ["symbol"],
        columns: ["Acquired", "Shares", "Total cost"],
      }),
    });
    const { user } = renderWithProviders(<SellEstimateDialog scope={{}} onClose={() => {}} />);
    const dialog = await screen.findByRole("dialog", { name: "What if I sell" });
    await user.click((await within(dialog).findAllByRole("button", { name: "Import lots" }))[1]);
    const importing = await screen.findByRole("dialog", { name: "Import lots" });
    await user.upload(within(importing).getByLabelText("File"), new File(
      ["Acquired,Shares,Total cost\n2025-01-02,10,100.00\n"], "lots.csv", { type: "text/csv" },
    ));
    expect(await within(importing).findByLabelText("Symbol")).toHaveValue("FUNDB");
  });

  it("reads every page of holdings", async () => {
    mockApi({
      "GET /investments/tax/unsold": (init: CallInit) => ok(init.params?.query?.cursor === "200"
        ? taxUnsoldOut({ holdings: [taxHoldingOut({ symbol: "BND", position_id: "p-2" })] })
        : taxUnsoldOut({ next_cursor: "200" })),
    });
    renderWithProviders(<SellEstimateDialog scope={{}} onClose={() => {}} />);
    const dialog = await screen.findByRole("dialog", { name: "What if I sell" });
    expect(await within(dialog).findByRole("button", { name: "BND · Index Brokerage" })).toBeInTheDocument();
    expect(within(dialog).getByRole("button", { name: "VTI · Index Brokerage" })).toBeInTheDocument();
  });

  it("hands the scenario to the agent in question mode", async () => {
    mockApi({
      "GET /agent-requests": ok([]),
      "GET /agent-requests/{id}": fail(404, "Request not found"),
    });
    vi.stubGlobal("ResizeObserver", class { observe() {} unobserve() {} disconnect() {} });
    const client = createMockAgentUi({ state: "connected" });
    const send = vi.spyOn(client, "send");
    const closed = vi.fn();
    const trigger = document.createElement("button");
    document.body.append(trigger);
    const { user } = renderWithProviders(
      <AgentProvider isAdmin client={client}>
        <SellEstimateDialog scope={{}} trigger={trigger} onClose={closed} />
      </AgentProvider>,
    );
    const dialog = await screen.findByRole("dialog", { name: "What if I sell" });
    await user.click(await within(dialog).findByRole("button", { name: "Ask Agent about this sale" }));
    expect(closed).toHaveBeenCalledOnce();
    const composer = await screen.findByRole("dialog", { name: /Agent/ });
    expect(composer).toHaveTextContent("What if I sell 20 VTI · First bought · Index Brokerage");
    await user.type(within(composer).getByRole("textbox", { name: "Your message" }), "Is this a good idea?");
    await user.keyboard("{Control>}{Enter}{/Control}");
    await vi.waitFor(() => expect(send).toHaveBeenCalledOnce());
    const sent = send.mock.calls[0][0];
    expect(sent.mode).toBe("question");
    expect(sent.anchors).toEqual([{ kind: "sell_estimate", position_id: "p-1", quantity: "20", method: "fifo" }]);
    vi.unstubAllGlobals();
    trigger.remove();
  });

  it("fills Shares from the holding picked, never the one before, and hides the last holding's result", async () => {
    let release: (() => void) | undefined;
    const vxusReady = new Promise<void>((resolve) => { release = resolve; });
    mockApi({
      "GET /investments/tax/unsold": ok(taxUnsoldOut({
        holdings: [taxHoldingOut(), taxHoldingOut({ symbol: "VXUS", position_id: "p-2", quantity: "12" })],
      })),
      "POST /positions/{position_id}/sell-estimate": async (init: CallInit) => {
        if (init.params?.path?.position_id === "p-2") {
          await vxusReady;
          return ok(estimate({ position_id: "p-2", symbol: "VXUS", count: "12", lot_shares: "12", estimated: "12" }));
        }
        return ok(estimate({ count: "80", lot_shares: "80" }));
      },
      "GET /agent-requests": ok([]),
    });
    vi.stubGlobal("ResizeObserver", class { observe() {} unobserve() {} disconnect() {} });
    const client = createMockAgentUi({ state: "connected" });
    const { user } = renderWithProviders(
      <AgentProvider isAdmin client={client}><SellEstimateDialog scope={{}} onClose={() => {}} /></AgentProvider>,
    );
    const dialog = await screen.findByRole("dialog", { name: "What if I sell" });
    const shares = await within(dialog).findByLabelText("Shares");
    await vi.waitFor(() => expect(shares).toHaveValue("80"));
    expect(await within(dialog).findByRole("region", { name: "Estimate" })).toBeInTheDocument();
    await user.click(within(dialog).getByRole("button", { name: "VXUS · Index Brokerage" }));
    // While VXUS's first answer is on its way: no 80, no VTI result, nothing to ask about.
    expect(shares).toHaveValue("");
    expect(within(dialog).queryByRole("region", { name: "Estimate" })).toBeNull();
    expect(within(dialog).queryByRole("button", { name: /about this sale/ })).toBeNull();
    release?.();
    await vi.waitFor(() => expect(shares).toHaveValue("12"));
    expect(await within(dialog).findByRole("region", { name: "Estimate" })).toBeInTheDocument();
    vi.unstubAllGlobals();
  });

  it("tells a screen reader what the estimate came to", async () => {
    renderWithProviders(<SellEstimateDialog scope={{}} onClose={() => {}} />);
    const dialog = await screen.findByRole("dialog", { name: "What if I sell" });
    const status = await within(dialog).findByRole("status");
    await vi.waitFor(() => expect(status).toHaveTextContent(
      "Proceeds $450.00, short-term gain +$50.00, long-term gain +$200.00",
    ));
  });

  it("shows the first ask's refusal", async () => {
    mockApi({
      "POST /positions/{position_id}/sell-estimate": fail(422, { code: "over_count", message: "VTI's lots hold more shares than the account" }),
    });
    renderWithProviders(<SellEstimateDialog scope={{}} onClose={() => {}} />);
    const dialog = await screen.findByRole("dialog", { name: "What if I sell" });
    expect(await within(dialog).findByText("VTI's lots hold more shares than the account")).toBeInTheDocument();
  });

  it("still offers to ask the agent after a refusal", async () => {
    mockApi({
      "POST /positions/{position_id}/sell-estimate": (init: CallInit) =>
        (init.body as { quantity: string }).quantity === "99"
          ? fail(422, { code: "more_than_held", message: "the account holds 20 shares of VTI; the sale is 99" })
          : ok(estimate()),
      "GET /agent-requests": ok([]),
    });
    vi.stubGlobal("ResizeObserver", class { observe() {} unobserve() {} disconnect() {} });
    const client = createMockAgentUi({ state: "connected" });
    const { user } = renderWithProviders(
      <AgentProvider isAdmin client={client}><SellEstimateDialog scope={{}} onClose={() => {}} /></AgentProvider>,
    );
    const dialog = await screen.findByRole("dialog", { name: "What if I sell" });
    const shares = await within(dialog).findByLabelText("Shares");
    await vi.waitFor(() => expect(shares).toHaveValue("20"));
    await user.clear(shares);
    await user.type(shares, "99");
    await within(dialog).findByText("the account holds 20 shares of VTI; the sale is 99");
    expect(within(dialog).getByRole("button", { name: "Ask Agent about this sale" })).toBeInTheDocument();
    vi.unstubAllGlobals();
  });

  it("names at most fifty lots in one estimate", async () => {
    const many = Array.from({ length: 51 }, (_, i) => ({
      id: `lot-${i}`, acquired_on: `2024-01-${String((i % 28) + 1).padStart(2, "0")}`, plan: `P${i}`, remaining: "1",
    }));
    mockApi({ "GET /positions/{position_id}/lots": ok({ lots: many }) });
    const { user } = renderWithProviders(<SellEstimateDialog scope={{}} onClose={() => {}} />);
    const dialog = await screen.findByRole("dialog", { name: "What if I sell" });
    const shares = await within(dialog).findByLabelText("Shares");
    await vi.waitFor(() => expect(shares).toHaveValue("20"));
    await user.clear(shares);
    await user.type(shares, "51");
    await user.click(within(dialog).getByRole("button", { name: "Choose lots" }));
    const fields = await within(dialog).findAllByLabelText(/^Shares from /);
    for (const field of fields.slice(0, 51)) await user.type(field, "1");
    expect(await within(dialog).findByText("Name at most 50 lots in one estimate.")).toBeInTheDocument();
    // Typing the fields one by one can pause past the debounce, so an
    // estimate of fifty lots or fewer may be asked on the way (#1386).
    expect(posts().some((body) => ((body as { lots?: unknown[] }).lots?.length ?? 0) > 50)).toBe(false);
  });

  it("reads the holdings again after Import lots", async () => {
    mockApi({
      "GET /investments/tax/unsold": ok(taxUnsoldOut({
        holdings: [taxHoldingOut({ symbol: "BND", position_id: null, lot_count: 0, not_in_lot: "20" })],
      })),
    });
    const { user } = renderWithProviders(<SellEstimateDialog scope={{}} onClose={() => {}} />);
    const dialog = await screen.findByRole("dialog", { name: "What if I sell" });
    await user.click(await within(dialog).findByRole("button", { name: "Import lots" }));
    const reads = () => apiMock.GET.mock.calls.filter(([path]) => path === "/investments/tax/unsold").length;
    const before = reads();
    const importing = await screen.findByRole("dialog", { name: "Import lots" });
    await user.click(within(importing).getByRole("button", { name: /Close/ }));
    await vi.waitFor(() => expect(reads()).toBeGreaterThan(before));
  });
});

