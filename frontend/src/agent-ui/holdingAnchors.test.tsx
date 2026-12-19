import { screen, waitFor } from "@testing-library/react";
import { Route, Routes, useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { HoldingsTable } from "../components/HoldingsTable";
import { mockApi, ok } from "../test/api";
import { holdingLine, portfolioAccountOut, portfolioOut } from "../test/fixtures";
import { renderWithProviders } from "../test/render";
import { AgentChip } from "./AgentChip";
import { AgentProvider } from "./AgentProvider";
import { Pickable } from "./Pickable";
import { holdingAnchor, lotAnchor } from "./holdingAnchors";
import { createMockAgentUi } from "./testClient";

beforeEach(() => {
  vi.stubGlobal("ResizeObserver", class { observe() {} unobserve() {} disconnect() {} });
});
afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

/** Synthetic holdings: EXCO entered in Purser in one account. */
const data = portfolioOut([portfolioAccountOut({
  account_id: "a-1",
  name: "Example Brokerage",
  lines: [{
    ...holdingLine({ symbol: "EXCO", source: "manual", position_id: "pos-1", market_value: "100.0000" }),
    manual_price: false, short_term_gain: null, long_term_gain: null,
  }],
})]);

const thread = (id: string, holdings: { account_id: string | null; symbol: string }[]) => ({
  id, mode: "question", status: "queued", kinds: ["holding"], created_at: "2026-12-10T12:00:00Z",
  queued_at: "2026-12-10T12:00:00Z", text_preview: "Why?", follow_up: false, transaction_ids: [],
  holdings, answered_at: null, seen_at: null,
});

describe("holding pins (#1341 2c)", () => {
  it("pins a holding row with its open thread, and opens the thread", async () => {
    mockApi({
      "GET /agent-requests": ok([thread("one", [{ account_id: "a-1", symbol: "EXCO" }]), thread("across", [{ account_id: null, symbol: "ACME" }])]),
      "GET /agent-requests/{id}": ok({}),
    });
    renderWithProviders(
      <AgentProvider isAdmin client={createMockAgentUi({ state: "connected" })}>
        <HoldingsTable data={data} columns="simple" find="" accountPage />
      </AgentProvider>,
    );
    const pin = await screen.findByRole("button", { name: "Open agent request about EXCO" });
    expect(pin).toBeVisible();
    // A thread about the security across the accounts pins no account's row.
    expect(screen.queryByRole("button", { name: "Open agent request about ACME" })).toBeNull();
  });
});

function Where() {
  return <output aria-label="Where">{useLocation().pathname}</output>;
}

describe("reference chips for holdings and lots (#1341 2c)", () => {
  it("opens a cited lot's holding page from its position", async () => {
    mockApi({
      "GET /lots/{lot_id}": ok({ id: "lot-1", position_id: "pos-1" }),
      "GET /holdings": ok([{ account_id: "a-1", symbol: "EXCO", position_id: "pos-1" }]),
    });
    const { user } = renderWithProviders(
      <Routes>
        <Route path="*" element={<><AgentChip target={{ kind: "lot", id: "lot-1" }} label="EXCO lot of 2026-01-02" /><Where /></>} />
      </Routes>,
      { route: "/" },
    );
    await user.click(screen.getByRole("button", { name: "EXCO lot of 2026-01-02" }));
    await waitFor(() => expect(screen.getByLabelText("Where")).toHaveTextContent("/accounts/a-1/holdings/EXCO"));
  });

  it("opens a picked holding or lot's page, and finds a lot on the page by its id", async () => {
    const { user } = renderWithProviders(
      <Routes>
        <Route path="*" element={<>
          <AgentChip target={holdingAnchor("EXCO", { columns: "simple" }, { account: "a-1" })} label="About EXCO" />
          <AgentChip target={lotAnchor("a-1", "EXCO")} label="About the rest" />
          <Where />
        </>} />
      </Routes>,
      { route: "/" },
    );
    await user.click(screen.getByRole("button", { name: "About EXCO" }));
    await waitFor(() => expect(screen.getByLabelText("Where")).toHaveTextContent("/accounts/a-1/holdings/EXCO"));
    await user.click(screen.getByRole("button", { name: "About the rest" }));
    await waitFor(() => expect(screen.getByLabelText("Where")).toHaveTextContent("/accounts/a-1/holdings/EXCO"));
  });

  it("reveals a cited lot already on the page", async () => {
    // jsdom lays nothing out: the row is shown.
    vi.spyOn(HTMLElement.prototype, "getClientRects").mockReturnValue([new DOMRect(0, 0, 10, 10)] as unknown as DOMRectList);
    const { user } = renderWithProviders(
      <>
        <Pickable anchor={lotAnchor("a-1", "EXCO", "lot-1")} label="Lot · EXCO"><div data-testid="lot-row">Lot row</div></Pickable>
        <AgentChip target={{ kind: "lot", id: "lot-1" }} label="EXCO lot" />
      </>,
    );
    await user.click(screen.getByRole("button", { name: "EXCO lot" }));
    expect(screen.getByTestId("lot-row")).toHaveAttribute("data-agent-reference");
  });
});
