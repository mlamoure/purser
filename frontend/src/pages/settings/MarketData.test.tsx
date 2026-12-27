import { screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { apiMock, fail, mockApi, ok } from "../../test/api";
import { renderWithProviders } from "../../test/render";
import { meQuery } from "../../lib/me";
import MarketData from "./MarketData";

/** Choose `item` from the ⋯ menu of the row named `name` (#1498). */
async function choose(user: ReturnType<typeof renderWithProviders>["user"], name: string, item: string) {
  await user.click(await screen.findByRole("button", { name: `More actions for ${name}` }));
  await user.click(await screen.findByRole("menuitem", { name: item }));
}


/** The provider and Fetch now are admin-only (#542). */
function renderMarketData(scopes = ["read", "write", "admin"]) {
  const view = renderWithProviders(<MarketData />);
  view.queryClient.setQueryData(meQuery.queryKey, { scopes } as never);
  return view;
}

/** The two provider cards (#1216), found by their titles. */
const stocks = async () => within(await screen.findByRole("region", { name: "Stocks and funds" }));
const cryptoCard = async () => within(await screen.findByRole("region", { name: "Crypto" }));

const CONFIG = {
  values: { price_provider: "none", price_fallback_provider: "none", price_stale_days: 7 },
  overridden: [],
  ai_api_key_set: false,
  oidc_client_secret_set: false,
  price_api_key_set: false,
  sync_reschedule_live: true,
  plaid_enabled: false,
  encryption: {},
};

const STATUS = {
  provider: "none",
  stale_days: 7,
  last_fetched_at: null,
  last_run_at: "2026-10-14T06:40:00Z",
  next_run_at: "2026-10-15T06:40:00Z",
  symbols: [
    { symbol: "ACME", close: "12.500000", price_as_of: "2026-10-01", source: "manual", stale: true },
    { symbol: "TEST", close: null, price_as_of: null, source: null, stale: true },
  ],
  last_failure: { at: "2026-10-14T06:40:00Z", symbol: "ACME", status: 404, reason: "not found" },
};

describe("Settings, Market data (#390, #678)", () => {
  it("saves the provider, a write-only key and the staleness threshold", async () => {
    mockApi({
      "GET /config": ok(CONFIG),
      "GET /prices/status": ok(STATUS),
      "GET /prices/symbols": ok([]),
      "POST /prices/test": ok({ ok: true, provider: "tiingo", status: null, reason: null }),
      "PUT /config": ok(CONFIG),
    });
    const { user } = renderMarketData();
    await user.selectOptions((await stocks()).getByLabelText("Provider"), "tiingo");
    await user.type(screen.getByLabelText(/API key/), "synthetic-key");
    const stale = screen.getByLabelText("Stale after (days)");
    await user.clear(stale);
    await user.type(stale, "10");
    await user.click((await stocks()).getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(apiMock.PUT).toHaveBeenCalledWith("/config", {
        body: { price_provider: "tiingo", price_stale_days: 10, price_api_key: "synthetic-key" },
      }),
    );
    // The new key was tested first (#682).
    expect(apiMock.POST).toHaveBeenCalledWith("/prices/test", {
      body: { provider: "tiingo", api_key: "synthetic-key" },
    });
  });

  it("never saves a key the provider refuses, and says why (#682)", async () => {
    mockApi({
      "GET /config": ok(CONFIG),
      "GET /prices/status": ok(STATUS),
      "GET /prices/symbols": ok([]),
      "POST /prices/test": ok({ ok: false, provider: "tiingo", status: 401, reason: "refused" }),
      "PUT /config": ok(CONFIG),
    });
    const { user } = renderMarketData();
    await user.selectOptions((await stocks()).getByLabelText("Provider"), "tiingo");
    await user.type(screen.getByLabelText(/API key/), "synthetic-bad-key");
    await user.click((await stocks()).getByRole("button", { name: "Save" }));
    expect(
      await screen.findByText("The key was not saved: the test failed, refused (HTTP 401)."),
    ).toBeInTheDocument();
    expect(apiMock.PUT).not.toHaveBeenCalled();
  });

  it("tests the saved key with Test connection (#682)", async () => {
    const saved = {
      ...CONFIG,
      values: { price_provider: "tiingo", price_fallback_provider: "none", price_stale_days: 7 },
      price_api_key_set: true,
    };
    mockApi({
      "GET /config": ok(saved),
      "GET /prices/status": ok(STATUS),
      "GET /prices/symbols": ok([]),
      "POST /prices/test": ok({ ok: true, provider: "tiingo", status: null, reason: null }),
    });
    const { user } = renderMarketData();
    await user.click(await screen.findByRole("button", { name: "Test connection" }));
    expect(
      await screen.findByText("Connection OK: tiingo answered with the saved key."),
    ).toBeInTheDocument();
    expect(apiMock.POST).toHaveBeenCalledWith("/prices/test", { body: { provider: "tiingo" } });
  });

  it("sums up the symbols it prices, links to Holdings, and runs fetch now (#684)", async () => {
    mockApi({
      "GET /config": ok(CONFIG),
      "GET /prices/status": ok(STATUS),
      "GET /prices/symbols": ok([]),
      "POST /prices/fetch": ok({
        provider: "none",
        skipped: "no price provider is configured",
        symbols: 2,
        fetched: 0,
        failed: [{ symbol: "TEST", status: 200, reason: "1 close(s) out of range dropped" }],
        accounts_projected: 1,
        accounts_failed: 0,
        stale: [],
      }),
    });
    const { user } = renderMarketData();
    expect(await screen.findByText(/Purser prices 2 symbols/)).toHaveTextContent(
      "Purser prices 2 symbols. Stale: ACME. No price: TEST. Each holding and where its price comes from is on the Investments page.",
    );
    expect(screen.getByRole("link", { name: "Investments" })).toHaveAttribute("href", "/investments");
    // The reason travels with the status: what went wrong, not only where.
    expect(screen.getByText(/Last failure: ACME \(HTTP 404, not found\)/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Fetch now" }));
    expect(await screen.findByRole("status")).toHaveTextContent(
      "Nothing fetched: no price provider is configured.",
    );
    expect(screen.getByRole("status")).toHaveTextContent(
      "1 symbol(s) failed: TEST (HTTP 200, 1 close(s) out of range dropped).",
    );
    expect(apiMock.POST).toHaveBeenCalledWith("/prices/fetch");
  });

  it.each(["0", "7.5", "10abc", "366", "1e2", "0x10", "+7"])(
    "refuses a staleness threshold of %s without calling the API",
    async (typed) => {
      // A whole number of days only: "7.5" and "10abc" are refused, not
      // quietly read as 7 and 10.
      mockApi({ "GET /config": ok(CONFIG), "GET /prices/status": ok(STATUS), "GET /prices/symbols": ok([]) });
      const { user } = renderMarketData();
      const stale = await screen.findByLabelText("Stale after (days)");
      await user.clear(stale);
      await user.type(stale, typed);
      await user.click((await stocks()).getByRole("button", { name: "Save" }));
      expect(await screen.findByText(/1 to 365/)).toBeInTheDocument();
      expect(apiMock.PUT).not.toHaveBeenCalled();
    },
  );

  it("shows a member the price status only, without reading GET /config (#542)", async () => {
    mockApi({ "GET /prices/status": ok(STATUS), "GET /prices/symbols": ok([]) });
    renderMarketData(["read", "write"]);
    expect(await screen.findByText(/Purser prices 2 symbols/)).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Stocks and funds" })).not.toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Crypto" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Fetch now" })).not.toBeInTheDocument();
    expect(apiMock.GET).not.toHaveBeenCalledWith("/config");
  });

  it("says, to every session, what Market data prices (#678, #689)", async () => {
    mockApi({ "GET /prices/status": ok(STATUS), "GET /prices/symbols": ok([]) });
    renderMarketData(["read", "write"]);
    expect(await screen.findByText(/Purser prices 2 symbols/)).toBeInTheDocument();
    expect(screen.getByText(/isn.t connected through SimpleFIN/)).toHaveTextContent(
      "Market data prices the holdings of every account that isn't connected through SimpleFIN. SimpleFIN accounts are valued by your bank.",
    );
    expect(screen.queryByText(/by hand/)).not.toBeInTheDocument();
    expect(screen.getByText(/Last run:/)).toHaveTextContent("Next run:");
  });

  it("saves a fallback provider and tests its new key first (#686)", async () => {
    mockApi({
      "GET /config": ok(CONFIG),
      "GET /prices/status": ok(STATUS),
      "GET /prices/symbols": ok([]),
      "POST /prices/test": ok({ ok: true, provider: "eodhd", status: null, reason: null }),
      "PUT /config": ok(CONFIG),
    });
    const { user } = renderMarketData();
    await user.selectOptions((await stocks()).getByLabelText("Provider"), "tiingo");
    await user.type(screen.getByLabelText(/^API key/), "synthetic-key");
    await user.selectOptions(screen.getByLabelText("Fallback provider"), "eodhd");
    expect(screen.getByText(/Exchanges worldwide/)).toBeInTheDocument();
    await user.type(screen.getByLabelText(/Fallback API key/), "synthetic-eod-key");
    await user.click((await stocks()).getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(apiMock.PUT).toHaveBeenCalledWith("/config", {
        body: {
          price_provider: "tiingo",
          price_stale_days: 7,
          price_fallback_provider: "eodhd",
          price_api_key: "synthetic-key",
          price_fallback_api_key: "synthetic-eod-key",
        },
      }),
    );
    expect(apiMock.POST).toHaveBeenCalledWith("/prices/test", {
      body: { provider: "eodhd", api_key: "synthetic-eod-key" },
    });
  });

  it("lists, saves and removes symbol settings (#686)", async () => {
    mockApi({
      "GET /config": ok(CONFIG),
      "GET /prices/status": ok(STATUS),
      "GET /prices/symbols": ok([
        { symbol: "ACME", skip_providers: true, aliases: {} },
        { symbol: "VOD", skip_providers: false, aliases: { eodhd: "VOD.LSE" } },
      ]),
      "PUT /prices/symbols/{symbol}": ok({ symbol: "TEST", skip_providers: false, aliases: { eodhd: "TEST.TO" } }),
      "DELETE /prices/symbols/{symbol}": ok({ symbol: "ACME", skip_providers: false, aliases: {} }),
    });
    const { user } = renderMarketData(["read", "write"]);
    expect(await screen.findByText("VOD.LSE")).toBeInTheDocument();
    const acme = screen.getByRole("row", { name: /ACME/ });
    expect(within(acme).getByText("no")).toBeInTheDocument(); // not fetched
    await user.type(screen.getByLabelText("Symbol"), "TEST");
    await user.type(screen.getByLabelText("EODHD ticker"), "TEST.TO");
    await user.click(screen.getByRole("button", { name: "Save symbol" }));
    await waitFor(() =>
      expect(apiMock.PUT).toHaveBeenCalledWith("/prices/symbols/{symbol}", {
        params: { path: { symbol: "TEST" } },
        body: { skip_providers: false, aliases: { tiingo: "", eodhd: "TEST.TO", coinbase: "" } },
      }),
    );
    await choose(user, "ACME", "Remove");
    await waitFor(() =>
      expect(apiMock.DELETE).toHaveBeenCalledWith("/prices/symbols/{symbol}", {
        params: { path: { symbol: "ACME" } },
      }),
    );
  });

  it("removes the prices fetched for a symbol priced by hand (#1017)", async () => {
    mockApi({
      "GET /config": ok(CONFIG),
      "GET /prices/status": ok(STATUS),
      "GET /prices/symbols": ok([]),
      "PUT /prices/symbols/{symbol}": ok({ symbol: "EXTOK", skip_providers: true, aliases: {} }),
      "DELETE /prices/symbols/{symbol}/provider-closes": ok({
        symbol: "EXTOK",
        dropped: 2,
        first: "2026-10-01",
        last: "2026-10-02",
        accounts_reprojected: 1,
        feed_accounts_revalued: 0,
        skip_providers: true,
      }),
    });
    const { user } = renderMarketData(["read", "write"]);
    await user.type(await screen.findByLabelText("Symbol"), "EXTOK");
    // Offered only for a symbol whose prices are entered by hand.
    expect(screen.queryByLabelText(/Also remove the prices already fetched/)).not.toBeInTheDocument();
    await user.click(screen.getByLabelText(/Don.t fetch prices for this symbol/));
    await user.click(screen.getByLabelText(/Also remove the prices already fetched/));
    await user.click(screen.getByRole("button", { name: "Save symbol" }));
    expect(await screen.findByText("Removed 2 fetched prices of EXTOK.")).toBeInTheDocument();
    expect(apiMock.PUT).toHaveBeenCalledWith("/prices/symbols/{symbol}", {
      params: { path: { symbol: "EXTOK" } },
      body: { skip_providers: true, aliases: { tiingo: "", eodhd: "", coinbase: "" } },
    });
    expect(apiMock.DELETE).toHaveBeenCalledWith("/prices/symbols/{symbol}/provider-closes", {
      params: { path: { symbol: "EXTOK" } },
    });
  });

  it("shows the saved setting when removing the fetched prices fails", async () => {
    let saved = false;
    mockApi({
      "GET /config": ok(CONFIG),
      "GET /prices/status": ok(STATUS),
      "GET /prices/symbols": () =>
        ok(saved ? [{ symbol: "EXTOK", skip_providers: true, aliases: {} }] : []),
      "PUT /prices/symbols/{symbol}": () => {
        saved = true;
        return ok({ symbol: "EXTOK", skip_providers: true, aliases: {} });
      },
      "DELETE /prices/symbols/{symbol}/provider-closes": fail(500, "store failed"),
    });
    const { user } = renderMarketData(["read", "write"]);
    await user.type(await screen.findByLabelText("Symbol"), "EXTOK");
    await user.click(screen.getByLabelText(/Don.t fetch prices for this symbol/));
    await user.click(screen.getByLabelText(/Also remove the prices already fetched/));
    await user.click(screen.getByRole("button", { name: "Save symbol" }));
    expect(await screen.findByText("store failed")).toBeInTheDocument();
    expect(await screen.findByRole("row", { name: /EXTOK/ })).toBeInTheDocument();
  });

  it("saving without the box removes nothing", async () => {
    mockApi({
      "GET /config": ok(CONFIG),
      "GET /prices/status": ok(STATUS),
      "GET /prices/symbols": ok([]),
      "PUT /prices/symbols/{symbol}": ok({ symbol: "EXTOK", skip_providers: true, aliases: {} }),
    });
    const { user } = renderMarketData(["read", "write"]);
    await user.type(await screen.findByLabelText("Symbol"), "EXTOK");
    await user.click(screen.getByLabelText(/Don.t fetch prices for this symbol/));
    await user.click(screen.getByRole("button", { name: "Save symbol" }));
    await waitFor(() => expect(apiMock.PUT).toHaveBeenCalled());
    expect(apiMock.DELETE).not.toHaveBeenCalled();
  });
  describe("crypto (#1211)", () => {
    const COIN = { symbol: "BAT", skip_providers: false, aliases: {}, kind: "crypto" };

    it("turns crypto prices on with no key, sending only the crypto provider", async () => {
      mockApi({
        "GET /config": ok(CONFIG),
        "GET /prices/status": ok(STATUS),
        "GET /prices/symbols": ok([]),
        "PUT /config": ok(CONFIG),
      });
      const { user } = renderMarketData();
      const card = await cryptoCard();
      const crypto = card.getByLabelText("Provider");
      expect(crypto).toHaveValue("none");
      expect(within(crypto).getAllByRole("option").map((o) => o.textContent)).toEqual(["Off", "Coinbase"]);
      expect(
        card.getByText(/asked for the daily US dollar price of each coin you hold, by its ticker only/),
      ).toBeInTheDocument();
      // Nothing to save until the choice changes.
      expect(card.getByRole("button", { name: "Save" })).toBeDisabled();
      await user.selectOptions(crypto, "coinbase");
      expect(card.queryByLabelText(/API key/)).not.toBeInTheDocument();
      await user.click(card.getByRole("button", { name: "Save" }));
      await waitFor(() =>
        expect(apiMock.PUT).toHaveBeenCalledWith("/config", { body: { price_crypto_provider: "coinbase" } }),
      );
      // No key, so nothing is tested before the save.
      expect(apiMock.POST).not.toHaveBeenCalled();
      expect(await card.findByText("Saved.")).toBeInTheDocument();
    });

    it("tests Coinbase with Test crypto prices once it is saved", async () => {
      mockApi({
        "GET /config": ok({ ...CONFIG, values: { ...CONFIG.values, price_crypto_provider: "coinbase" } }),
        "GET /prices/status": ok(STATUS),
        "GET /prices/symbols": ok([]),
        "POST /prices/test": ok({ ok: true, provider: "coinbase", status: null, reason: null }),
      });
      const { user } = renderMarketData();
      const card = await cryptoCard();
      expect(card.getByLabelText("Provider")).toHaveValue("coinbase");
      // The stock provider is none: only the crypto test is offered.
      expect(screen.queryByRole("button", { name: "Test connection" })).not.toBeInTheDocument();
      await user.click(card.getByRole("button", { name: "Test crypto prices" }));
      expect(await card.findByText("Connection OK: coinbase answered.")).toBeInTheDocument();
      expect(apiMock.POST).toHaveBeenCalledWith("/prices/test", { body: { provider: "coinbase" } });
    });

    it("shows a failed Coinbase test as the other providers' do", async () => {
      mockApi({
        "GET /config": ok({ ...CONFIG, values: { ...CONFIG.values, price_crypto_provider: "coinbase" } }),
        "GET /prices/status": ok(STATUS),
        "GET /prices/symbols": ok([]),
        "POST /prices/test": ok({ ok: false, provider: "coinbase", status: 503, reason: "refused" }),
      });
      const { user } = renderMarketData();
      await user.click(await screen.findByRole("button", { name: "Test crypto prices" }));
      expect(await screen.findByText("Connection test failed: refused (HTTP 503).")).toBeInTheDocument();
    });

    it("makes a symbol crypto: a Coinbase pair in place of the stock tickers", async () => {
      mockApi({
        "GET /config": ok(CONFIG),
        "GET /prices/status": ok(STATUS),
        "GET /prices/symbols": ok([]),
        "PUT /prices/symbols/{symbol}": ok(COIN),
      });
      const { user } = renderMarketData(["read", "write"]);
      await user.type(await screen.findByLabelText("Symbol"), "bat");
      const type = screen.getByLabelText("Type");
      expect(type).toHaveValue("security");
      expect(within(type).getAllByRole("option").map((o) => o.textContent)).toEqual(["Stock or fund", "Crypto"]);
      expect(screen.queryByLabelText("Coinbase pair")).not.toBeInTheDocument();
      await user.selectOptions(type, "crypto");
      expect(screen.queryByLabelText("Tiingo ticker")).not.toBeInTheDocument();
      expect(screen.queryByLabelText("EODHD ticker")).not.toBeInTheDocument();
      // The pair asked when the field is left empty.
      const pair = screen.getByLabelText("Coinbase pair");
      expect(pair).toHaveAttribute("placeholder", "BAT-USD");
      expect(pair).toHaveAccessibleDescription("Left empty, Purser asks for BAT-USD.");
      await user.click(screen.getByRole("button", { name: "Save symbol" }));
      await waitFor(() =>
        expect(apiMock.PUT).toHaveBeenCalledWith("/prices/symbols/{symbol}", {
          params: { path: { symbol: "bat" } },
          body: { skip_providers: false, aliases: { tiingo: "", eodhd: "", coinbase: "" }, kind: "crypto" },
        }),
      );
    });

    it("asks a symbol already written as a pair as it is", async () => {
      mockApi({ "GET /prices/status": ok(STATUS), "GET /prices/symbols": ok([]) });
      const { user } = renderMarketData(["read", "write"]);
      await user.type(await screen.findByLabelText("Symbol"), "BTC-USD");
      await user.selectOptions(screen.getByLabelText("Type"), "crypto");
      expect(screen.getByLabelText("Coinbase pair")).toHaveAttribute("placeholder", "BTC-USD");
      expect(screen.getByText("Left empty, Purser asks for BTC-USD.")).toBeInTheDocument();
    });

    it("shows a refused pair as a plain message", async () => {
      mockApi({
        "GET /prices/status": ok(STATUS),
        "GET /prices/symbols": ok([]),
        "PUT /prices/symbols/{symbol}": fail(
          422,
          "ETH-EUR is priced in EUR; only USD pairs are priced (such as ETH-USD)",
        ),
      });
      const { user } = renderMarketData(["read", "write"]);
      await user.type(await screen.findByLabelText("Symbol"), "ETHER");
      await user.selectOptions(screen.getByLabelText("Type"), "crypto");
      await user.type(screen.getByLabelText("Coinbase pair"), "ETH-EUR");
      await user.click(screen.getByRole("button", { name: "Save symbol" }));
      expect(await screen.findByRole("alert")).toHaveTextContent(
        "ETH-EUR is priced in EUR; only USD pairs are priced (such as ETH-USD)",
      );
    });

    it("lists a crypto symbol with its marker and pair, and edits it without changing its type", async () => {
      mockApi({
        "GET /prices/status": ok(STATUS),
        "GET /prices/symbols": ok([
          COIN,
          { symbol: "BITCOIN", skip_providers: false, aliases: { coinbase: "BTC-USD" }, kind: "crypto" },
          { symbol: "VOD", skip_providers: false, aliases: { eodhd: "VOD.LSE" }, kind: "security" },
        ]),
        "PUT /prices/symbols/{symbol}": ok(COIN),
      });
      const { user } = renderMarketData(["read", "write"]);
      const bat = await screen.findByRole("row", { name: /BAT/ });
      expect(within(bat).getByText("crypto")).toBeInTheDocument();
      expect(within(bat).getByText("BAT-USD")).toBeInTheDocument(); // the pair asked
      const bitcoin = screen.getByRole("row", { name: /BITCOIN/ });
      expect(within(bitcoin).getByText("BTC-USD")).toBeInTheDocument();
      const vod = screen.getByRole("row", { name: /VOD/ });
      expect(within(vod).queryByText("crypto")).not.toBeInTheDocument();

      await choose(user, "BITCOIN", "Edit");
      expect(screen.getByLabelText("Type")).toHaveValue("crypto");
      expect(screen.getByLabelText("Coinbase pair")).toHaveValue("BTC-USD");
      await user.click(screen.getByLabelText(/Don.t fetch prices for this symbol/));
      await user.click(screen.getByRole("button", { name: "Save symbol" }));
      await waitFor(() =>
        expect(apiMock.PUT).toHaveBeenCalledWith("/prices/symbols/{symbol}", {
          params: { path: { symbol: "BITCOIN" } },
          body: { skip_providers: true, aliases: { tiingo: "", eodhd: "", coinbase: "BTC-USD" }, kind: "crypto" },
        }),
      );
    });

    it("shows a crypto symbol typed in as crypto, and keeps its type when saved", async () => {
      mockApi({
        "GET /prices/status": ok(STATUS),
        "GET /prices/symbols": ok([COIN]),
        "PUT /prices/symbols/{symbol}": ok(COIN),
      });
      const { user } = renderMarketData(["read", "write"]);
      await screen.findByRole("row", { name: /BAT/ });
      await user.type(screen.getByLabelText("Symbol"), "bat");
      expect(screen.getByLabelText("Type")).toHaveValue("crypto");
      await user.click(screen.getByRole("button", { name: "Save symbol" }));
      await waitFor(() =>
        expect(apiMock.PUT).toHaveBeenCalledWith("/prices/symbols/{symbol}", {
          params: { path: { symbol: "bat" } },
          body: { skip_providers: false, aliases: { tiingo: "", eodhd: "", coinbase: "" } },
        }),
      );
    });

    it("says why crypto was not fetched, beside the stock provider's reason", async () => {
      const fetchOut = {
        provider: "tiingo",
        skipped: null,
        crypto_provider: "none",
        crypto_skipped: "crypto prices are off (Settings, Market data)",
        symbols: 3,
        fetched: 4,
        failed: [],
        accounts_projected: 1,
        accounts_failed: 0,
        stale: [],
      };
      mockApi({
        "GET /config": ok(CONFIG),
        "GET /prices/status": ok(STATUS),
        "GET /prices/symbols": ok([]),
        "POST /prices/fetch": ok(fetchOut),
      });
      const { user } = renderMarketData();
      await user.click(await screen.findByRole("button", { name: "Fetch now" }));
      expect(await screen.findByRole("status")).toHaveTextContent(
        "Fetched 4 close(s) for 3 symbol(s). Not asked: crypto prices are off (Settings, Market data). Re-valued 1 account(s).",
      );
    });

    it("says nothing was fetched when neither provider was asked", async () => {
      mockApi({
        "GET /config": ok(CONFIG),
        "GET /prices/status": ok(STATUS),
        "GET /prices/symbols": ok([]),
        "POST /prices/fetch": ok({
          provider: "none",
          skipped: "no price provider is configured",
          crypto_provider: "none",
          crypto_skipped: "crypto prices are off (Settings, Market data)",
          symbols: 2,
          fetched: 0,
          failed: [],
          accounts_projected: 0,
          accounts_failed: 0,
          stale: [],
        }),
      });
      const { user } = renderMarketData();
      await user.click(await screen.findByRole("button", { name: "Fetch now" }));
      expect(await screen.findByRole("status")).toHaveTextContent(
        "Nothing fetched: no price provider is configured; crypto prices are off (Settings, Market data).",
      );
    });

    it("tells every session why its crypto symbols have no price while crypto prices are off", async () => {
      const status = {
        ...STATUS,
        crypto_provider: "none",
        symbols: [
          ...STATUS.symbols.map((r) => ({ ...r, kind: "security" })),
          { symbol: "BTC-USD", close: null, price_as_of: null, source: null, stale: true, kind: "crypto" },
        ],
      };
      mockApi({ "GET /prices/status": ok(status), "GET /prices/symbols": ok([]) });
      renderMarketData(["read", "write"]);
      expect(await screen.findByText(/Crypto prices are off/)).toHaveTextContent(
        "Crypto prices are off, so Purser fetches no price for BTC-USD.",
      );
    });

    it("says nothing about crypto when crypto prices are on", async () => {
      const status = {
        ...STATUS,
        crypto_provider: "coinbase",
        symbols: [{ symbol: "BTC-USD", close: "97000.00", price_as_of: "2026-10-13", source: "coinbase", stale: false, kind: "crypto" }],
      };
      mockApi({ "GET /prices/status": ok(status), "GET /prices/symbols": ok([]) });
      renderMarketData(["read", "write"]);
      expect(await screen.findByText(/Purser prices 1 symbol/)).toBeInTheDocument();
      expect(screen.queryByText(/Crypto prices are off/)).not.toBeInTheDocument();
    });
  });

  describe("a section per kind of holding, with each provider's terms (#1216)", () => {
    const ROUTES = {
      "GET /config": ok(CONFIG),
      "GET /prices/status": ok(STATUS),
      "GET /prices/symbols": ok([]),
      "PUT /config": ok(CONFIG),
    };
    const termsLink = (name: string) => screen.queryByRole("link", { name });

    it("shows Stocks and funds, then Crypto, each saying what its provider is asked for", async () => {
      mockApi(ROUTES);
      renderMarketData();
      const regions = await screen.findAllByRole("region");
      const titles = regions.map((r) => r.querySelector("h2")?.textContent);
      expect(titles.slice(0, 2)).toEqual(["Stocks and funds", "Crypto"]);
      expect((await stocks()).getByText(/asked for the daily closes of your stocks, ETFs and funds/)).toBeInTheDocument();
      expect((await cryptoCard()).getByText(/daily US dollar price of each coin you hold/)).toBeInTheDocument();
    });

    it("states a stock provider's terms only while it is chosen, linked to its own page", async () => {
      mockApi(ROUTES);
      const { user } = renderMarketData();
      const card = await stocks();
      expect(termsLink("Tiingo's pricing page")).not.toBeInTheDocument();
      expect(termsLink("EODHD's terms")).not.toBeInTheDocument();

      await user.selectOptions(card.getByLabelText("Provider"), "tiingo");
      const tiingo = termsLink("Tiingo's pricing page")!;
      expect(tiingo).toHaveAttribute("href", "https://www.tiingo.com/about/pricing");
      expect(tiingo).toHaveAttribute("target", "_blank");
      expect(tiingo).toHaveAttribute("rel", "noreferrer");
      expect(tiingo.parentElement).toHaveTextContent(
        "Tiingo's pricing page says its free plan is for your own personal use only.",
      );
      expect(termsLink("EODHD's terms")).not.toBeInTheDocument();
      // The coverage help stays beside it.
      expect(card.getByText(/US stocks, ETFs and mutual funds/)).toBeInTheDocument();

      await user.selectOptions(card.getByLabelText("Provider"), "eodhd");
      const eodhd = termsLink("EODHD's terms")!;
      expect(eodhd).toHaveAttribute("href", "https://eodhd.com/financial-apis/terms-conditions");
      expect(eodhd).toHaveAttribute("target", "_blank");
      expect(eodhd.parentElement).toHaveTextContent("EODHD's terms apply.");
      expect(termsLink("Tiingo's pricing page")).not.toBeInTheDocument();
      expect(card.getByText(/A free key allows 20 requests a day and one year of history/)).toBeInTheDocument();

      // A fallback's terms show under the fallback.
      await user.selectOptions(card.getByLabelText("Fallback provider"), "tiingo");
      expect(termsLink("Tiingo's pricing page")).toBeInTheDocument();
      expect(termsLink("EODHD's terms")).toBeInTheDocument();

      await user.selectOptions(card.getByLabelText("Provider"), "none");
      expect(termsLink("Tiingo's pricing page")).not.toBeInTheDocument();
      expect(termsLink("EODHD's terms")).not.toBeInTheDocument();
    });

    it("offers Twelve Data as the provider: its terms, its limits and a key to save", async () => {
      mockApi({
        ...ROUTES,
        "POST /prices/test": ok({ ok: true, provider: "twelvedata", status: null, reason: null }),
      });
      const { user } = renderMarketData();
      const card = await stocks();
      expect(termsLink("Twelve Data's terms")).not.toBeInTheDocument();

      await user.selectOptions(card.getByLabelText("Provider"), "twelvedata");
      const twelve = termsLink("Twelve Data's terms")!;
      expect(twelve).toHaveAttribute("href", "https://twelvedata.com/terms");
      expect(twelve).toHaveAttribute("target", "_blank");
      expect(twelve.parentElement).toHaveTextContent("Twelve Data's terms apply.");
      expect(card.getByText(/8 requests a minute and 800 a day/)).toBeInTheDocument();

      await user.type(card.getByLabelText(/^API key/), "synthetic-td-key");
      await user.click(card.getByRole("button", { name: "Save" }));
      await waitFor(() =>
        expect(apiMock.PUT).toHaveBeenCalledWith("/config", {
          body: { price_provider: "twelvedata", price_stale_days: 7, price_api_key: "synthetic-td-key" },
        }),
      );
      expect(apiMock.POST).toHaveBeenCalledWith("/prices/test", {
        body: { provider: "twelvedata", api_key: "synthetic-td-key" },
      });
    });

    it("states Coinbase's terms only while Coinbase is chosen", async () => {
      mockApi(ROUTES);
      const { user } = renderMarketData();
      const card = await cryptoCard();
      expect(termsLink("Coinbase's Market Data Terms")).not.toBeInTheDocument();
      await user.selectOptions(card.getByLabelText("Provider"), "coinbase");
      const coinbase = termsLink("Coinbase's Market Data Terms")!;
      expect(coinbase).toHaveAttribute("href", "https://www.coinbase.com/legal/market_data");
      expect(coinbase).toHaveAttribute("target", "_blank");
      expect(coinbase.parentElement).toHaveTextContent(
        "No key. Coinbase's Market Data Terms apply and allow personal use.",
      );
      await user.selectOptions(card.getByLabelText("Provider"), "none");
      expect(termsLink("Coinbase's Market Data Terms")).not.toBeInTheDocument();
    });

    it("saves each section on its own: the stocks Save sends nothing about crypto", async () => {
      mockApi(ROUTES);
      const { user } = renderMarketData();
      await user.selectOptions((await cryptoCard()).getByLabelText("Provider"), "coinbase");
      const card = await stocks();
      await user.selectOptions(card.getByLabelText("Provider"), "eodhd");
      await user.click(card.getByRole("button", { name: "Save" }));
      await waitFor(() =>
        expect(apiMock.PUT).toHaveBeenCalledWith("/config", {
          body: { price_provider: "eodhd", price_stale_days: 7 },
        }),
      );
      expect(apiMock.PUT).toHaveBeenCalledTimes(1);
    });

    it("keeps Test connection and Test fallback in Stocks and funds", async () => {
      const saved = {
        ...CONFIG,
        values: { price_provider: "tiingo", price_fallback_provider: "eodhd", price_stale_days: 7, price_crypto_provider: "none" },
        price_api_key_set: true,
        price_fallback_api_key_set: true,
      };
      mockApi({ ...ROUTES, "GET /config": ok(saved), "POST /prices/test": ok({ ok: true, provider: "eodhd", status: null, reason: null }) });
      const { user } = renderMarketData();
      const card = await stocks();
      expect(card.getByRole("button", { name: "Test connection" })).toBeInTheDocument();
      await user.click(card.getByRole("button", { name: "Test fallback" }));
      expect(await card.findByText("Connection OK: eodhd answered with the saved key.")).toBeInTheDocument();
      expect(apiMock.POST).toHaveBeenCalledWith("/prices/test", { body: { provider: "eodhd" } });
      // Crypto prices are off: no crypto test.
      expect((await cryptoCard()).queryByRole("button", { name: "Test crypto prices" })).not.toBeInTheDocument();
    });
  });
});

describe("Settings, Market data: benchmarks (#1344)", () => {
  const card = async () => within(await screen.findByRole("region", { name: "Benchmarks" }));

  it("adds a preset and another symbol, makes one the default and saves the list", async () => {
    mockApi({
      "GET /config": ok({ ...CONFIG, values: { ...CONFIG.values, price_benchmarks: ["SPY"] } }),
      "GET /prices/status": ok(STATUS),
      "GET /prices/symbols": ok([]),
      "PUT /config": ok(CONFIG),
    });
    const { user } = renderMarketData();
    const benchmarks = await card();
    expect(benchmarks.getByRole("list", { name: "Benchmarks" })).toHaveTextContent("S&P 500 (SPY)default");
    expect(benchmarks.getByRole("button", { name: "Save" })).toBeDisabled();
    await user.click(benchmarks.getByRole("button", { name: "+ US bonds (BND)" }));
    await user.type(benchmarks.getByLabelText("Another symbol"), "gspc.indx");
    await user.click(benchmarks.getByRole("button", { name: "Add" }));
    await user.click(benchmarks.getByRole("button", { name: "Make BND the default" }));
    await user.click(benchmarks.getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(apiMock.PUT).toHaveBeenCalledWith("/config", { body: { price_benchmarks: ["BND", "SPY", "GSPC.INDX"] } }),
    );
  });

  it("saves an empty list: compare with nothing", async () => {
    mockApi({
      "GET /config": ok({ ...CONFIG, values: { ...CONFIG.values, price_benchmarks: ["SPY"] } }),
      "GET /prices/status": ok(STATUS),
      "GET /prices/symbols": ok([]),
      "PUT /config": ok(CONFIG),
    });
    const { user } = renderMarketData();
    const benchmarks = await card();
    await user.click(benchmarks.getByRole("button", { name: "Remove SPY" }));
    expect(benchmarks.getByText("No benchmark: performance is compared with nothing.")).toBeInTheDocument();
    await user.click(benchmarks.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(apiMock.PUT).toHaveBeenCalledWith("/config", { body: { price_benchmarks: [] } }));
  });

  it("is not offered to a member", async () => {
    mockApi({ "GET /prices/status": ok(STATUS), "GET /prices/symbols": ok([]) });
    renderMarketData(["read"]);
    await screen.findByText("ACME");
    expect(screen.queryByRole("region", { name: "Benchmarks" })).not.toBeInTheDocument();
  });
});

describe("Settings, Market data: the class ETFs of Your target mix (#1347, decision 374)", () => {
  const card = async () => within(await screen.findByRole("region", { name: "Class ETFs" }));
  const DEFAULTS = { us_stocks: "VTI", international_stocks: "VXUS", bonds: "BND", cash: "BIL", real_estate: "VNQ" };
  const withEtfs = (etfs: Record<string, string>) => ({ ...CONFIG, values: { ...CONFIG.values, price_class_benchmarks: etfs } });

  it("edits one ETF per class and saves the whole map, an empty field clearing its class", async () => {
    mockApi({
      "GET /config": ok(withEtfs(DEFAULTS)),
      "GET /prices/status": ok(STATUS),
      "GET /prices/symbols": ok([]),
      "PUT /config": ok(withEtfs(DEFAULTS)),
    });
    const { user } = renderMarketData();
    const etfs = await card();
    expect(etfs.getByLabelText("US stocks")).toHaveValue("VTI");
    expect(etfs.getByLabelText("Commodities")).toHaveValue("");
    expect(etfs.getByRole("button", { name: "Save" })).toBeDisabled();
    await user.clear(etfs.getByLabelText("Bonds"));
    await user.type(etfs.getByLabelText("Commodities"), "qgld");
    await user.click(etfs.getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(apiMock.PUT).toHaveBeenCalledWith("/config", {
        body: {
          price_class_benchmarks: {
            us_stocks: "VTI", international_stocks: "VXUS", bonds: "", cash: "BIL", real_estate: "VNQ",
            commodities: "QGLD", crypto: "", other: "",
          },
        },
      }),
    );
  });

  it("restores the defaults", async () => {
    mockApi({
      "GET /config": ok({ ...withEtfs({ us_stocks: "QTOT" }), overridden: ["price_class_benchmarks"] }),
      "GET /prices/status": ok(STATUS),
      "GET /prices/symbols": ok([]),
      "DELETE /config/{key}": ok(withEtfs(DEFAULTS)),
    });
    const { user } = renderMarketData();
    const etfs = await card();
    expect(etfs.getByLabelText("Bonds")).toHaveValue("");
    await user.click(etfs.getByRole("button", { name: "Restore defaults" }));
    await waitFor(() =>
      expect(apiMock.DELETE).toHaveBeenCalledWith("/config/{key}", { params: { path: { key: "price_class_benchmarks" } } }),
    );
    await waitFor(() => expect(etfs.getByLabelText("Bonds")).toHaveValue("BND"));
  });

  it("shows a refused symbol as a plain message", async () => {
    mockApi({
      "GET /config": ok(withEtfs(DEFAULTS)),
      "GET /prices/status": ok(STATUS),
      "GET /prices/symbols": ok([]),
      "PUT /config": fail(422, "symbol 'not a ticker' is not a ticker"),
    });
    const { user } = renderMarketData();
    const etfs = await card();
    await user.type(etfs.getByLabelText("Other"), "not a ticker");
    await user.click(etfs.getByRole("button", { name: "Save" }));
    expect(await etfs.findByText(/is not a ticker/)).toBeInTheDocument();
  });

  it("lists, to every session, each class ETF with its newest close and whether a target uses it", async () => {
    mockApi({
      "GET /prices/status": ok({
        ...STATUS,
        class_benchmarks: [
          { class: "us_stocks", symbol: "VTI", price_as_of: "2026-10-13", price_only: false, in_use: true },
          { class: "bonds", symbol: "BND", price_as_of: null, price_only: false, in_use: true },
          { class: "real_estate", symbol: "VNQ", price_as_of: null, price_only: false, in_use: false },
        ],
      }),
      "GET /prices/symbols": ok([]),
    });
    renderMarketData(["read"]);
    const list = await screen.findByRole("list", { name: "Class ETFs" });
    const items = within(list).getAllByRole("listitem").map((li) => li.textContent);
    expect(items).toEqual([
      "US stocks: VTI, latest close Oct 13, 2026 · in a target",
      "Bonds: BND, no close yet · in a target",
      "Real estate: VNQ, no close yet",
    ]);
    expect(screen.queryByRole("region", { name: "Class ETFs" })).not.toBeInTheDocument();
  });
});
