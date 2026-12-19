import { useState } from "react";
import { cleanup, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AgentProvider } from "../../agent-ui/AgentProvider";
import { pickedItem } from "../../agent-ui/Pickable";
import { createMockAgentUi } from "../../agent-ui/testClient";
import { apiMock, fail, mockApi, ok } from "../../test/api";
import { renderWithProviders } from "../../test/render";
import { allocationHistoryOut, allocationOut, allocationTargetOut } from "../../test/fixtures";
import type { AllocationScope } from "../../lib/allocation";
import type { PerformanceView } from "../../lib/performance";
import { AllocationTab, type LocationBy } from "./Allocation";

/** The tab with its view and grid choice held here, as the pages hold them. */
function Harness({ scope = {}, onLocation, end = "", accountName, closed }: {
  scope?: AllocationScope;
  onLocation?: (by: LocationBy) => void;
  end?: string;
  accountName?: string;
  closed?: boolean;
}) {
  const [view, setView] = useState<PerformanceView>({ period: "1y", start: "", end, custom: false, benchmarks: null });
  const [by, setBy] = useState<LocationBy>("tax_treatment");
  return (
    <AllocationTab scope={scope} view={view} onChange={(change) => setView((v) => ({ ...v, ...change }))}
      location={by} onLocation={(next) => { setBy(next); onLocation?.(next); }}
      accountName={accountName} closed={closed} />
  );
}

const reads = () => apiMock.GET.mock.calls.filter(([path]) => path === "/investments/allocation").map(([, init]) => init?.params?.query);
const historyReads = () => apiMock.GET.mock.calls.filter(([path]) => path === "/investments/allocation/history").map(([, init]) => init?.params?.query);
const rowOf = (table: HTMLElement, text: string) => within(table).getAllByRole("row").find((r) => r.textContent?.includes(text))!;

let restoreModal: () => void;

beforeEach(() => {
  // The mix over time is its own read; a test that is about it routes its own.
  mockApi({ "GET /investments/allocation/history": ok(allocationHistoryOut()) });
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

describe("Allocation tab (#1345)", () => {
  it("draws the mix: the positive classes on the bar, every class in the table", async () => {
    mockApi({ "GET /investments/allocation": ok(allocationOut()) });
    renderWithProviders(<Harness scope={{ group: "retirement" }} />);
    const card = await screen.findByRole("region", { name: "Asset mix" });
    expect(within(card).getByRole("heading")).toHaveTextContent("Your asset mix");
    const bar = within(card).getByRole("img");
    expect([...bar.querySelectorAll("rect")].map((r) => [r.dataset.class, r.getAttribute("width")])).toEqual([
      ["us_stocks", "508"], ["bonds", "390"], ["crypto", "34"], ["unclassified", "68"],
    ]);
    expect(bar).toHaveAccessibleName("Asset mix: US stocks 50.8%, Bonds 39.0%, Crypto 3.4%, Unclassified 6.8%");
    const table = within(card).getByRole("table", { name: "Asset mix" });
    expect(rowOf(table, "US stocks")).toHaveTextContent("US stocks$6,000.0052.2%2 holdings");
    // Negative account cash (margin) is a negative row, never a bar length.
    expect(rowOf(table, "Cash")).toHaveTextContent("Cash-$300.00-2.6%1 holding");
    expect(rowOf(table, "Total$")).toHaveTextContent("Total$11,500.00100.0%");
    expect(reads()).toEqual([{ group: "retirement" }]);
  });

  it("opens a class to its holdings, each with its part and where its mix came from", async () => {
    mockApi({ "GET /investments/allocation": ok(allocationOut()) });
    const { user } = renderWithProviders(<Harness />);
    const table = await screen.findByRole("table", { name: "Asset mix" });
    await user.click(within(table).getByRole("button", { name: "US stocks" }));
    const blend = within(table).getByRole("row", { name: "SYNTD in US stocks" });
    expect(blend).toHaveTextContent("SYNTDExample Target Fund · 54% of it$5,400.0047.0%set by you");
    expect(within(blend).getByRole("link", { name: "SYNTD" })).toHaveAttribute("href", "/accounts/a-1/holdings/SYNTD");
    const held = within(table).getByRole("row", { name: "SYNTX in US stocks" });
    expect(held).toHaveTextContent("SYNTXExample Total Market$600.005.2%set by your agent");
    // Held in two accounts: no one holding page to open.
    expect(within(held).queryByRole("link")).toBeNull();
    await user.click(within(table).getByRole("button", { name: "Cash" }));
    expect(within(table).getByRole("row", { name: "Cash in Cash" })).toHaveTextContent("Cashin your accounts-$300.00-2.6%account cash");
    await user.click(within(table).getByRole("button", { name: "Crypto" }));
    expect(within(table).getByRole("row", { name: "COIN-USD in Crypto" })).toHaveTextContent("crypto");
  });

  it("sets a ticker in monospace and a fund's description in the page's font", async () => {
    const all = allocationOut();
    const plan = "Example Target Retirement 2050 Trust";
    mockApi({ "GET /investments/allocation": ok({
      ...all,
      classes: all.classes.map((c) => c.class !== "bonds" ? c : {
        ...c,
        parts: [...c.parts, { ...c.parts[0], symbol: plan, name: null, account_id: "a-3" }],
      }),
    }) });
    const { user } = renderWithProviders(<Harness />);
    const table = await screen.findByRole("table", { name: "Asset mix" });
    await user.click(within(table).getByRole("button", { name: "Bonds" }));
    expect(within(table).getByRole("link", { name: "SYNTD" })).toHaveClass("font-mono");
    expect(within(table).getByRole("link", { name: plan })).not.toHaveClass("font-mono");
  });

  it("opens Classify from a stored mix with its shares, and Clear removes it", async () => {
    mockApi({
      "GET /investments/allocation": ok(allocationOut()),
      "PUT /investments/allocation/mix": ok({ symbol: "SYNTD", mix: null, origin: null }),
    });
    const { user } = renderWithProviders(<Harness />);
    const table = await screen.findByRole("table", { name: "Asset mix" });
    await user.click(within(table).getByRole("button", { name: "Bonds" }));
    await user.click(within(table).getByRole("button", { name: "set by you: classify SYNTD" }));
    const dialog = screen.getByRole("dialog", { name: "What does SYNTD hold?" });
    expect(within(dialog).getByLabelText("US stocks")).toHaveValue("54");
    expect(within(dialog).getByLabelText("Bonds")).toHaveValue("46");
    await user.click(within(dialog).getByRole("button", { name: "Clear" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(apiMock.PUT).toHaveBeenCalledWith("/investments/allocation/mix", { body: { symbol: "SYNTD", mix: null } });
    // The tab reads the mix again.
    await waitFor(() => expect(reads().length).toBe(2));
  });

  it("lists what is unclassified: Classify for the six largest, the rest under N more", async () => {
    mockApi({
      "GET /investments/allocation": ok(allocationOut()),
      "PUT /investments/allocation/mix": ok({ symbol: "SYNU1", mix: { us_stocks: "100" }, origin: "manual" }),
    });
    const { user } = renderWithProviders(<Harness />);
    const card = await screen.findByRole("region", { name: "Unclassified" });
    expect(within(card).getByRole("heading")).toHaveTextContent("$800.00 (7.0%) is unclassified");
    expect(within(card).getAllByRole("button", { name: /^Classify / }).map((b) => b.textContent))
      .toEqual(["Classify SYNU1", "Classify SYNU2", "Classify SYNU3", "Classify SYNU4", "Classify SYNU5", "Classify SYNU6"]);
    await user.click(within(card).getByRole("button", { name: "2 more" }));
    const table = screen.getByRole("table", { name: "Asset mix" });
    expect(within(table).getByRole("button", { name: "Unclassified" })).toHaveAttribute("aria-expanded", "true");
    expect(within(table).getByRole("row", { name: "SYNU8 in Unclassified" })).toHaveTextContent("SYNU8$100.000.9%Classify");
    await user.click(within(card).getByRole("button", { name: "Classify SYNU1" }));
    const dialog = screen.getByRole("dialog", { name: "What does SYNU1 hold?" });
    expect(dialog).toHaveTextContent("Example Target Retirement 2050 Trust");
    expect(within(dialog).queryByRole("button", { name: "Clear" })).toBeNull();
    await user.click(within(dialog).getByRole("button", { name: "All US stocks" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(apiMock.PUT).toHaveBeenCalledWith("/investments/allocation/mix", { body: { symbol: "SYNU1", mix: { us_stocks: "100" } } });
  });

  it("hides the Unclassified card when everything is classified", async () => {
    const all = allocationOut();
    mockApi({ "GET /investments/allocation": ok({
      ...all,
      classes: all.classes.filter((c) => c.class !== "unclassified"),
      unclassified: { value: "0.0000", share: "0.0", symbols: [] },
    }) });
    renderWithProviders(<Harness />);
    await screen.findByRole("region", { name: "Asset mix" });
    expect(screen.queryByRole("region", { name: "Unclassified" })).toBeNull();
  });

  it("puts each class by tax type or by account group, with a dash for none", async () => {
    mockApi({ "GET /investments/allocation": ok(allocationOut()) });
    const onLocation = vi.fn();
    const { user } = renderWithProviders(<Harness onLocation={onLocation} />);
    const card = await screen.findByRole("region", { name: "Where each class sits" });
    const table = within(card).getByRole("table");
    expect(within(table).getAllByRole("columnheader").map((h) => h.textContent))
      .toEqual(["Asset class", "Taxable", "Tax-deferred", "Tax-free", "Total"]);
    expect(rowOf(table, "US stocks")).toHaveTextContent("US stocks$600.0010.0%$5,400.0090.0%—$6,000.00");
    expect(rowOf(table, "Bonds")).toHaveTextContent("Bonds—$4,600.00100.0%—$4,600.00");
    expect(rowOf(table, "Total$")).toHaveTextContent("Total$1,000.00$10,500.00$0.00$11,500.00");
    await user.click(within(card).getByRole("button", { name: "By account group" }));
    expect(onLocation).toHaveBeenCalledWith("group");
    expect(within(table).getAllByRole("columnheader").map((h) => h.textContent))
      .toEqual(["Asset class", "Brokerage", "Retirement", "Other", "Total"]);
    // One read answers both groupings.
    expect(reads().length).toBe(1);
  });

  it("leaves the location card off an account page, where one account fills one column", async () => {
    mockApi({ "GET /investments/allocation": ok(allocationOut()) });
    renderWithProviders(<Harness scope={{ account: "a-1" }} />);
    await screen.findByRole("region", { name: "Asset mix" });
    expect(screen.queryByRole("region", { name: "Where each class sits" })).toBeNull();
    expect(reads()).toEqual([{ account: "a-1" }]);
  });

  it("reads the mix on the as-of day", async () => {
    mockApi({ "GET /investments/allocation": ok(allocationOut()) });
    const { user } = renderWithProviders(<Harness />);
    const field = await screen.findByDisplayValue("2026-11-17");
    await user.clear(field);
    await user.type(field, "2026-06-30{Enter}");
    await waitFor(() => expect(reads().at(-1)).toEqual({ as_of: "2026-06-30" }));
  });

  it("draws the mix over time for the period, with the end shares as its legend and no sentence", async () => {
    mockApi({ "GET /investments/allocation": ok(allocationOut()) });
    const { user } = renderWithProviders(<Harness scope={{ group: "retirement" }} />);
    const card = await screen.findByRole("region", { name: "Mix over time" });
    expect(await within(card).findByRole("img", { name: "Share of each asset class over the period" })).toBeInTheDocument();
    expect(within(card).getByRole("list", { name: "Shares at the end of the period" }))
      .toHaveTextContent("US stocks 52.2%Bonds 40.0%Cash -2.6%Crypto 3.5%Unclassified 7.0%");
    expect(within(card).queryByRole("paragraph")).toBeNull();
    expect(historyReads()).toEqual([{ group: "retirement", period: "1y" }]);
    // The period chips choose the chart's period; the table's day stays.
    await user.click(within(screen.getByRole("group", { name: "Period" })).getByRole("button", { name: "5Y" }));
    await waitFor(() => expect(historyReads().at(-1)).toEqual({ group: "retirement", period: "5y" }));
    expect(reads()).toEqual([{ group: "retirement" }]);
  });

  it("ends the chart on the as-of day", async () => {
    mockApi({ "GET /investments/allocation": ok(allocationOut()) });
    const { user } = renderWithProviders(<Harness />);
    const field = await screen.findByDisplayValue("2026-11-17");
    await user.clear(field);
    await user.type(field, "2026-06-30{Enter}");
    await waitFor(() => expect(historyReads().at(-1)).toEqual({ period: "1y", end: "2026-06-30" }));
  });

  it("keeps the cards when the mix over time cannot be read", async () => {
    mockApi({
      "GET /investments/allocation": ok(allocationOut()),
      "GET /investments/allocation/history": fail(500, "boom"),
    });
    renderWithProviders(<Harness />);
    const card = await screen.findByRole("region", { name: "Mix over time" });
    expect(await within(card).findByRole("alert")).toHaveTextContent("Could not load the mix over time");
    expect(screen.getByRole("region", { name: "Asset mix" })).toBeInTheDocument();
  });

  it("shows a failed read as an error", async () => {
    mockApi({ "GET /investments/allocation": fail(500, "boom") });
    renderWithProviders(<Harness />);
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not load the asset mix");
  });

  it("asks the agent to classify the unclassified funds: a change request with each fund as an item", async () => {
    const send = await askToClassify(allocationOut());
    expect(send.mode).toBe("change");
    expect(send.text).toBe("Classify these from each fund's fact sheet.");
    expect(send.anchors).toEqual(
      Array.from({ length: 8 }, (_, i) => ({ kind: "allocation", view: "unclassified", symbol: `SYNU${i + 1}` })),
    );
  });

  it("sends one anchor for what is unclassified past the twenty a request carries", async () => {
    const all = allocationOut();
    const symbols = Array.from({ length: 21 }, (_, i) => ({ symbol: `SYNV${i + 1}`, name: null, value: "10.0000" }));
    const send = await askToClassify({ ...all, unclassified: { ...all.unclassified, symbols } }, { group: "retirement" });
    expect(send.anchors).toEqual([{ kind: "allocation", view: "unclassified", group: "retirement" }]);
  });

  it("lets the agent be asked about the mix, a class, the grid, what is unclassified and the chart", async () => {
    mockApi({ "GET /investments/allocation": ok(allocationOut()) });
    const { user } = renderWithProviders(<Harness scope={{ group: "retirement" }} />);
    const mix = await screen.findByRole("region", { name: "Asset mix" });
    expect(picked(mix)).toEqual({ kind: "allocation", view: "mix", group: "retirement" });
    expect(pickedLabel(rowOf(within(mix).getByRole("table"), "Bonds"))).toBe("Bonds · $4,600.00");
    expect(picked(rowOf(within(mix).getByRole("table"), "Bonds")))
      .toEqual({ kind: "allocation", view: "mix", group: "retirement", asset_class: "bonds" });
    expect(picked(screen.getByRole("region", { name: "Unclassified" })))
      .toEqual({ kind: "allocation", view: "unclassified", group: "retirement" });
    const grid = screen.getByRole("region", { name: "Where each class sits" });
    expect(picked(grid)).toEqual({ kind: "allocation", view: "location", group: "retirement", location_by: "tax_treatment" });
    await user.click(within(grid).getByRole("button", { name: "By account group" }));
    expect(picked(screen.getByRole("region", { name: "Where each class sits" }))).toMatchObject({ location_by: "group" });
    const history = allocationHistoryOut();
    await waitFor(() => expect(picked(screen.getByRole("region", { name: "Mix over time" }))).toEqual({
      kind: "chart", chart: "asset_mix", group: "retirement",
      range: { start: history.period.start, end: history.period.end },
    }));
    // A past day rides with each pick.
    const asOf = screen.getByLabelText("As of");
    await user.clear(asOf);
    await user.type(asOf, "2026-01-15{Enter}");
    await waitFor(() => expect(picked(screen.getByRole("region", { name: "Asset mix" }))).toMatchObject({ as_of: "2026-01-15" }));
  });
});

describe("Target and drift (#1347, decision 373)", () => {
  it("adds Target and Drift columns in neutral text, and a target bar", async () => {
    mockApi({ "GET /investments/allocation": ok(allocationTargetOut()) });
    renderWithProviders(<Harness />);
    const card = await screen.findByRole("region", { name: "Asset mix" });
    const table = within(card).getByRole("table", { name: "Asset mix" });
    expect(within(table).getAllByRole("columnheader").map((h) => h.textContent)).toEqual(
      ["Asset class", "Value", "Share", "Target", "Drift", "From"],
    );
    // At phone width the class cell's second line carries the target and drift
    // in points (the columns are hidden there); jsdom draws both.
    expect(rowOf(table, "US stocks")).toHaveTextContent(
      "US stocksTarget 60.0% · -7.8 pts$6,000.0052.2%60.0%-7.8 pts · -$900.002 holdings");
    expect(rowOf(table, "Bonds")).toHaveTextContent(
      "BondsTarget 30.0% · +10.0 pts$4,600.0040.0%30.0%+10.0 pts · +$1,150.001 holding");
    // A class the target names that nothing is in: listed at 0.
    expect(rowOf(table, "Real estate")).toHaveTextContent(
      "Real estateTarget 10.0% · -10.0 pts$0.000.0%10.0%-10.0 pts · -$1,150.000 holdings");
    // Unclassified has no target, and no second line.
    expect(rowOf(table, "Unclassified")).toHaveTextContent(/^Unclassified\$800\.007\.0%——8 holdings$/);
    const phone = within(rowOf(table, "Bonds")).getByText("Target 30.0% · +10.0 pts");
    expect(phone).toHaveClass("sm:hidden");
    for (const name of ["Target", "Drift"]) {
      expect(within(table).getByRole("columnheader", { name })).toHaveClass("hidden", "sm:table-cell");
    }
    expect(rowOf(table, "Total$")).toHaveTextContent("Total$11,500.00100.0%100.0%");
    // Drift is a number, never a signal: no gain or loss tone anywhere in it.
    for (const cell of within(table).getAllByTestId("drift")) {
      expect(cell.outerHTML).not.toMatch(/text-(success|destructive|warning)/);
    }
    expect(card.textContent).not.toMatch(/\b(buy|sell|rebalanc|over-?weight|under-?weight)/i);
    const target = within(card).getByRole("img", { name: /^Target/ });
    // Drawn from the stored target itself (four places), not the shown shares.
    expect([...target.querySelectorAll("rect")].map((r) => [r.dataset.class, r.getAttribute("width")])).toEqual([
      ["us_stocks", "600"], ["bonds", "300"], ["real_estate", "100"],
    ]);
    expect(target).toHaveAccessibleName("Target: US stocks 60%, Bonds 30%, Real estate 10%");
    expect(card).toHaveTextContent("Target · set by you");
    expect(card).toHaveTextContent("Unclassified has no target");
    expect(within(card).getByRole("button", { name: "Edit target" })).toBeInTheDocument();
    expect(within(card).queryByRole("button", { name: "Set a target" })).toBeNull();
  });

  it("offers Set a target without one, and its dialog names the scope", async () => {
    mockApi({ "GET /investments/allocation": ok({ ...allocationOut(), target: null }) });
    const { user } = renderWithProviders(<Harness scope={{ group: "retirement" }} />);
    const card = await screen.findByRole("region", { name: "Asset mix" });
    const table = within(card).getByRole("table", { name: "Asset mix" });
    expect(within(table).queryByRole("columnheader", { name: "Target" })).toBeNull();
    expect(within(card).queryByRole("img", { name: /^Target/ })).toBeNull();
    await user.click(within(card).getByRole("button", { name: "Set a target" }));
    expect(screen.getByRole("dialog", { name: "Target for Retirement" })).toBeInTheDocument();
  });

  it("saves a target for the scope and reads the mix again", async () => {
    mockApi({
      "GET /investments/allocation": ok({ ...allocationOut(), target: null }),
      "PUT /investments/allocation/target": ok({
        account_id: "a-9", group: null, mix: { us_stocks: "60.0000", bonds: "40.0000" }, origin: "manual",
        updated_at: "2026-11-17T12:00:00Z",
      }),
    });
    const { user } = renderWithProviders(<Harness scope={{ account: "a-9" }} accountName="Index Brokerage" />);
    const card = await screen.findByRole("region", { name: "Asset mix" });
    await user.click(within(card).getByRole("button", { name: "Set a target" }));
    const dialog = screen.getByRole("dialog", { name: "Target for Index Brokerage" });
    await user.type(within(dialog).getByLabelText("US stocks"), "60");
    await user.type(within(dialog).getByLabelText("Bonds"), "40");
    await user.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(apiMock.PUT).toHaveBeenCalledWith("/investments/allocation/target", {
      body: { account_id: "a-9", mix: { us_stocks: "60", bonds: "40" } },
    });
    await waitFor(() => expect(reads().length).toBe(2));
  });

  it("shows a closed account's target and drift, read-only", async () => {
    mockApi({ "GET /investments/allocation": ok(allocationTargetOut()) });
    renderWithProviders(<Harness scope={{ account: "a-9" }} accountName="Old Brokerage" closed />);
    const card = await screen.findByRole("region", { name: "Asset mix" });
    expect(within(card).getByRole("columnheader", { name: "Drift" })).toBeInTheDocument();
    expect(within(card).queryByRole("button", { name: "Edit target" })).toBeNull();
    expect(within(card).queryByRole("button", { name: "Set a target" })).toBeNull();
  });

  it("draws a target of four places at its own shares", async () => {
    const answer = allocationTargetOut();
    mockApi({ "GET /investments/allocation": ok({
      ...answer,
      target: { ...answer.target!, mix: { us_stocks: "33.3333", bonds: "33.3333", real_estate: "33.3334" } },
    }) });
    renderWithProviders(<Harness />);
    const card = await screen.findByRole("region", { name: "Asset mix" });
    const target = within(card).getByRole("img", { name: /^Target/ });
    // Pixel widths only (the bar's one use of numbers), to the thousandth.
    const widths = [...target.querySelectorAll("rect")].map((r) => Number(r.getAttribute("width")));
    [333.333, 333.333, 333.334].forEach((width, i) => expect(widths[i]).toBeCloseTo(width, 3));
    expect(target).toHaveAccessibleName("Target: US stocks 33.3333%, Bonds 33.3333%, Real estate 33.3334%");
  });

  it("shows no target on a past day, whatever is set today", async () => {
    // The server's answer for a past day: no target and no drift (#1414).
    mockApi({ "GET /investments/allocation": ok({ ...allocationOut(), target: null }) });
    renderWithProviders(<Harness end="2026-01-15" />);
    const card = await screen.findByRole("region", { name: "Asset mix" });
    expect(reads()).toEqual([{ as_of: "2026-01-15" }]);
    const table = within(card).getByRole("table", { name: "Asset mix" });
    expect(within(table).queryByRole("columnheader", { name: "Target" })).toBeNull();
    expect(within(table).queryByRole("columnheader", { name: "Drift" })).toBeNull();
    expect(within(card).queryByRole("img", { name: /^Target/ })).toBeNull();
    expect(card).not.toHaveTextContent(/Target|Drift|pts/);
  });

  it("offers no target on a tax-type scope or a past day", async () => {
    mockApi({ "GET /investments/allocation": ok({ ...allocationOut(), target: null }) });
    renderWithProviders(<Harness scope={{ tax_treatment: "taxable" }} />);
    const card = await screen.findByRole("region", { name: "Asset mix" });
    expect(within(card).queryByRole("button", { name: "Set a target" })).toBeNull();
    cleanup();
    renderWithProviders(<Harness end="2026-01-15" />);
    const past = await screen.findByRole("region", { name: "Asset mix" });
    expect(within(past).queryByRole("button", { name: "Set a target" })).toBeNull();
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

/** Opens "Have Agent classify them" and sends the request as it opens. */
async function askToClassify(answer: ReturnType<typeof allocationOut>, scope: AllocationScope = {}) {
  mockApi({
    "GET /investments/allocation": ok(answer),
    "GET /agent-requests": ok([]),
    "GET /agent-requests/{id}": fail(404, "Request not found"),
  });
  vi.stubGlobal("ResizeObserver", class { observe() {} unobserve() {} disconnect() {} });
  const client = createMockAgentUi({ state: "connected" });
  const send = vi.spyOn(client, "send");
  const { user } = renderWithProviders(
    <AgentProvider isAdmin client={client}><Harness scope={scope} /></AgentProvider>,
    { route: "/investments?tab=allocation" },
  );
  const card = await screen.findByRole("region", { name: "Unclassified" });
  await user.click(await within(card).findByRole("button", { name: "Have Agent classify them" }));
  const composer = await screen.findByRole("dialog", { name: /Agent/ });
  expect(within(composer).getByRole("textbox", { name: "Your message" })).toHaveValue(
    "Classify these from each fund's fact sheet.",
  );
  await user.keyboard("{Control>}{Enter}{/Control}");
  await vi.waitFor(() => expect(send).toHaveBeenCalledOnce());
  vi.unstubAllGlobals();
  return send.mock.calls[0][0];
}
