import { act, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { components } from "../../api/schema";
import { AgentProvider } from "../../agent-ui/AgentProvider";
import { createMockAgentUi } from "../../agent-ui/testClient";
import { apiMock, fail, ok } from "../../test/api";
import { accountOut, balanceChartOut } from "../../test/fixtures";
import { renderWithProviders } from "../../test/render";
import { shownText, spokenText } from "../../test/a11y";
import { routeOverview, txRow } from "../../test/overview";
import { BalanceCard } from "../../components/BalanceCard";
import { ComingUpCard } from "./ComingUpCard";
import { FakeLive } from "../../test/live";
import { closeTip, focusTip } from "../../test/tooltip";

type ScheduleOut = components["schemas"]["ScheduleOut"];

const checking = accountOut({ id: "a-chk", name: "Checking", path: "assets.checking", type: "checking", balance: "1000.0000" });
const savings = accountOut({ id: "a-sav", name: "Savings", path: "assets.savings", type: "savings", balance: "500.0000" });

const expected = (n: number, date: string, over = {}) =>
  txRow({ id: `e${n}`, date, status: "expected", payee: `Payee ${n}`, amount: "-10.0000", ...over });

const schedule = (over: Partial<ScheduleOut>): ScheduleOut =>
  ({ id: "s-1", amount_type: "fixed", ...over }) as ScheduleOut;

type Alert = components["schemas"]["BalanceChartAlertOut"];

/** The forecast-alone chart read Coming up asks for (history=off): today
 * at `start`, then `days`; `lowest` the marked point, and its alerts. */
function forecastChart(start: string, days: [string, string][], lowest: number, alerts: Alert[] = []) {
  return balanceChartOut({
    history: [["2026-11-17", start]],
    forecast: days.map(([date, value]) => ({ date, value })),
    lowest,
    over: { history: null, alerts },
  });
}

function transactionCalls() {
  return apiMock.GET.mock.calls
    .filter(([path]) => path === "/transactions")
    .map(([, init]) => (init as { params: { query: Record<string, unknown> } }).params.query);
}

describe("ComingUpCard", () => {
  it("lists the next 30 days soonest first, each linking to its account, an estimate marked", async () => {
    routeOverview({
      accounts: [checking, savings],
      // Newest first, as the server orders them.
      expected: [
        expected(3, "2026-12-10", { payee: "City Power", schedule_id: "s-est", amount_estimated: true, amount_source: "Average of the last 3 payments", amount: "-95.0000" }),
        // Read without an account, a transfer comes from its outgoing side, sized positive.
        expected(2, "2026-11-20", { is_transfer: true, payee: null, transfer_account_path: "assets.savings", amount: "200.0000" }),
        expected(1, "2026-11-18", { payee: "Northwind Payroll", amount: "2400.0000" }),
      ],
      charts: { "a-chk": forecastChart("1000.00", [["2026-11-20", "800.00"], ["2026-12-01", "3200.00"]], 1) },
    });
    renderWithProviders(<ComingUpCard />);

    const card = await screen.findByRole("region", { name: "Coming up" });
    const list = await within(card).findByRole("list", { name: "Expected transactions" });
    const rows = within(list).getAllByRole("listitem");
    expect(rows.map((r) => r.firstChild?.textContent)).toEqual(["Nov 18", "Nov 20", "Dec 10"]);
    const pay = within(rows[0]).getByRole("link", { name: "Northwind Payroll" });
    // A plan opens in its register's Upcoming view (#1186).
    expect(pay).toHaveAttribute("href", "/accounts/a-chk?status=upcoming&transaction=e1");
    expect(within(rows[0]).getByText("+$2,400.00")).toHaveClass("text-success", "tabular-nums");
    expect(within(rows[1]).getByRole("link", { name: "Transfer to Savings" })).toBeInTheDocument();
    expect(within(rows[1]).getByText("Checking")).toBeInTheDocument();
    expect(within(rows[1]).getByText("-$200.00")).not.toHaveClass("text-success");
    expect(await within(rows[2]).findByText("estimated")).toHaveClass("sr-only");
    expect(spokenText(rows[2])).toContain("estimated −$95.00");
    expect(await focusTip(rows[2].querySelector<HTMLElement>('[tabindex="0"]')!)).toHaveTextContent("Average of the last 3 payments");
    await closeTip();
    expect(shownText(rows[2])).toContain("≈ −$95.00");
    // The mark is the row's own: the schedules are not read for it (#1901).
    expect(apiMock.GET).not.toHaveBeenCalledWith("/schedules", expect.anything());

    expect(transactionCalls()[0]).toEqual({ status: ["expected"], start: "2026-11-17", end: "2026-12-17", limit: 8 });
    // The forecast line opens the account's forecast (#1144).
    expect(await within(card).findByRole("link", { name: "Checking stays above $800.00 for the next 30 days." })).toHaveAttribute(
      "href",
      "/accounts/a-chk?forecast=30",
    );
    expect(within(card).getByRole("link", { name: "Bills & income" })).toHaveAttribute("href", "/schedules");
    // Savings is not a checking account: no forecast read for it.
    const chartReads = apiMock.GET.mock.calls.filter(([path]) => path === "/accounts/{account_id}/charts/balance");
    expect(chartReads.map(([, init]) => init)).toEqual([
      { params: { path: { account_id: "a-chk" }, query: { history: "off", forecast: 30 } } },
    ]);
  });

  it("links an entry made by hand and dated today to Unmatched, where it waits for the bank (#1186)", async () => {
    routeOverview({
      accounts: [checking],
      expected: [
        expected(2, "2026-11-19", { payee: "Book Shop", origin: "human" }),
        expected(1, "2026-11-17", { payee: "Corner Cafe", origin: "human" }),
      ],
    });
    renderWithProviders(<ComingUpCard />);
    const list = await screen.findByRole("list", { name: "Expected transactions" });
    expect(await within(list).findByRole("link", { name: "Corner Cafe" })).toHaveAttribute(
      "href",
      "/accounts/a-chk?status=unmatched&transaction=e1",
    );
    // Dated ahead, it is a plan.
    expect(within(list).getByRole("link", { name: "Book Shop" })).toHaveAttribute(
      "href",
      "/accounts/a-chk?status=upcoming&transaction=e2",
    );
  });

  it("lists a transfer under its outgoing account as money out, an estimated one marked with its sign", async () => {
    const card = accountOut({ id: "a-cc", name: "Example Card", path: "liabilities.card", type: "credit_card", balance: "-300.0000" });
    routeOverview({
      accounts: [checking, savings, card],
      expected: [
        expected(2, "2026-12-05", {
          is_transfer: true,
          payee: null,
          account_path: "assets.checking",
          transfer_account_path: "liabilities.card",
          schedule_id: "s-card",
          amount_estimated: true,
          amount: "300.0000",
        }),
        expected(1, "2026-11-20", {
          is_transfer: true,
          payee: null,
          account_path: "assets.checking",
          transfer_account_path: "assets.savings",
          amount: "200.0000",
        }),
      ],
    });
    renderWithProviders(<ComingUpCard />);

    const list = await screen.findByRole("list", { name: "Expected transactions" });
    const [toSavings, toCard] = within(list).getAllByRole("listitem");
    expect(await within(toSavings).findByRole("link", { name: "Transfer to Savings" })).toHaveAttribute(
      "href",
      "/accounts/a-chk?status=upcoming&transaction=e1",
    );
    expect(within(toSavings).getByText("Checking")).toBeInTheDocument();
    expect(within(toSavings).getByText("-$200.00")).not.toHaveClass("text-success");
    expect(within(toSavings).queryByText(/Transfer from/)).not.toBeInTheDocument();

    expect(within(toCard).getByRole("link", { name: "Transfer to Example Card" })).toBeInTheDocument();
    expect(within(toCard).getByText("Checking")).toBeInTheDocument();
    expect(await within(toCard).findByText("estimated")).toHaveClass("sr-only");
    expect(spokenText(toCard)).toContain("estimated −$300.00");
    expect(shownText(toCard)).toContain("≈ −$300.00");
  });

  it("shows the eight soonest when more are expected", async () => {
    const many = Array.from({ length: 11 }, (_, i) => expected(i, `2026-12-${String(16 - i).padStart(2, "0")}`));
    routeOverview({ expected: many });
    renderWithProviders(<ComingUpCard />);
    const list = await screen.findByRole("list", { name: "Expected transactions" });
    const days = within(list).getAllByRole("listitem").map((r) => r.firstChild?.textContent);
    expect(days).toEqual(["Dec 6", "Dec 7", "Dec 8", "Dec 9", "Dec 10", "Dec 11", "Dec 12", "Dec 13"]);
    expect(transactionCalls().at(-1)).toMatchObject({ offset: 3, limit: 8 });
  });

  it("warns when checking falls below its minimum balance", async () => {
    routeOverview({
      accounts: [checking],
      charts: {
        "a-chk": forecastChart("1000.00", [["2026-11-25", "150.00"]], 1, [
          { kind: "below_minimum", date: "2026-11-25", value: "150.00", threshold: "250.00", opening: false },
        ]),
      },
    });
    renderWithProviders(<ComingUpCard />);
    const line = await screen.findByText(/falls below/);
    expect(line).toHaveTextContent(
      "Checking falls below its minimum balance of $250.00 on Nov 25, 2026, lowest $150.00 on Nov 25, 2026.",
    );
    expect(line.closest("p")).toHaveClass("text-warning");
    expect(line.closest("a")).toHaveAttribute("href", "/accounts/a-chk?forecast=30");
  });

  it("warns when checking falls below zero", async () => {
    routeOverview({
      accounts: [checking],
      charts: {
        "a-chk": forecastChart("100.00", [["2026-11-25", "-40.00"], ["2026-11-30", "900.00"]], 1, [
          { kind: "below_zero", date: "2026-11-25", value: "-40.00", threshold: "0", opening: false },
        ]),
      },
    });
    renderWithProviders(<ComingUpCard />);
    expect(await screen.findByText(/falls below/)).toHaveTextContent(
      "Checking falls below zero on Nov 25, 2026, lowest -$40.00 on Nov 25, 2026.",
    );
  });

  it("names both days when checking falls below its minimum and then below zero", async () => {
    routeOverview({
      accounts: [checking],
      charts: {
        "a-chk": forecastChart("1000.00", [["2026-11-22", "180.00"], ["2026-11-25", "-40.00"]], 2, [
          { kind: "below_zero", date: "2026-11-25", value: "-40.00", threshold: "0", opening: false },
          { kind: "below_minimum", date: "2026-11-22", value: "180.00", threshold: "250.00", opening: false },
        ]),
      },
    });
    renderWithProviders(<ComingUpCard />);
    expect(await screen.findByTestId("coming-up-alert")).toHaveTextContent(
      "Checking falls below its minimum balance of $250.00 on Nov 22, 2026 and below zero on Nov 25, 2026, " +
        "lowest -$40.00 on Nov 25, 2026.",
    );
  });

  it("says an account already below a line is below it now (#1333)", async () => {
    routeOverview({
      accounts: [checking],
      charts: {
        "a-chk": forecastChart("-50.00", [["2026-11-17", "450.00"], ["2026-11-25", "100.00"]], 0, [
          { kind: "below_zero", date: "2026-11-17", value: "-50.00", threshold: "0", opening: true },
          { kind: "below_minimum", date: "2026-11-17", value: "-50.00", threshold: "250.00", opening: true },
        ]),
      },
    });
    renderWithProviders(<ComingUpCard />);
    expect(await screen.findByTestId("coming-up-alert")).toHaveTextContent(
      "Checking is below its minimum balance of $250.00 and below zero now, lowest -$50.00 on Nov 17, 2026.",
    );
  });

  it("names two checking accounts at most", async () => {
    const three = [1, 2, 3].map((n) =>
      accountOut({ id: `a-${n}`, name: `Checking ${n}`, path: `assets.checking${n}`, type: "checking", balance: "10.0000" }),
    );
    routeOverview({
      accounts: three,
      charts: Object.fromEntries(three.map((a) => [a.id, forecastChart("10.00", [["2026-11-17", "10.00"]], 0)])),
    });
    renderWithProviders(<ComingUpCard />);
    expect(await screen.findByRole("link", { name: /Checking 2 stays above/ })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /Checking 1 stays above/ })).toBeInTheDocument();
    expect(screen.queryByText(/Checking 3/)).not.toBeInTheDocument();
  });

  it("says nothing is expected when there are no schedules", async () => {
    routeOverview();
    renderWithProviders(<ComingUpCard />);
    expect(await screen.findByText(/Nothing expected in the next 30 days/)).toBeInTheDocument();
    await waitFor(() => expect(apiMock.GET).toHaveBeenCalledWith("/accounts", expect.anything()));
    // No schedule rows: GET /schedules is not read (an unrouted read would
    // fail, but routeOverview routes it, so check the calls).
    expect(apiMock.GET).not.toHaveBeenCalledWith("/schedules", expect.anything());
  });

  it("shows the Balance card's lowest point and below-minimum day from the same read (#1333)", async () => {
    // One answer for both: the read the server sends Coming up and the
    // Balance card for the same ranges.
    const read = forecastChart("1000.00", [["2026-11-17", "1000.00"], ["2026-11-22", "180.00"], ["2026-11-25", "150.00"], ["2026-11-30", "900.00"]], 3, [
      { kind: "below_minimum", date: "2026-11-22", value: "180.00", threshold: "250.00", opening: false },
    ]);
    read.markers.push({ kind: "minimum_balance", value: "250.00" });
    read.tiles = { ...read.tiles, lowest: { ...read.tiles.lowest!, below_minimum: "100.00" } };
    routeOverview({ accounts: [checking], charts: { "a-chk": read } });
    renderWithProviders(
      <>
        <ComingUpCard />
        <BalanceCard account={checking} ranges={{ history: "3m", forecast: "30" }} onRangesChange={() => {}} />
      </>,
    );
    const line = await screen.findByTestId("coming-up-alert");
    const tiles = await screen.findByTestId("balance-summary-tiles");
    const alerts = screen.getByTestId("balance-alerts");
    // The lowest point: $150.00 on Nov 25 in both.
    expect(line).toHaveTextContent("lowest $150.00 on Nov 25, 2026");
    expect(tiles.children[1]).toHaveTextContent("Lowest$150.00Nov 25, 2026 · $100.00 below your $250 minimum");
    // The day it first goes below the minimum: Nov 22 in both.
    expect(line).toHaveTextContent("below its minimum balance of $250.00 on Nov 22, 2026");
    expect(alerts).toHaveTextContent("Falls below your $250 minimum on Nov 22, 2026.");
  });

  it("shows a failed read as an error", async () => {
    routeOverview({ over: { "GET /transactions": fail(500, "database unavailable") } });
    renderWithProviders(<ComingUpCard />);
    expect(await screen.findByText("Could not load expected transactions: database unavailable")).toBeInTheDocument();
  });
});

it("sends the original slot when a picked schedule occurrence was moved", async () => {
  routeOverview({
    accounts: [checking],
    expected: [expected(1, "2026-12-10", { payee: "City Power", schedule_id: "s-1" })],
    schedules: [schedule({ id: "s-1" })],
    over: {
      "GET /agent-requests/{id}": ok({ id: "request", status: "queued", entries: [], anchors: [] }),
      "GET /schedules/{schedule_id}": ok({
        instances: [{ transaction_id: "e1", occurrence_date: "2026-12-05" }],
      }),
    },
  });
  vi.stubGlobal("ResizeObserver", class {
    observe() {}
    unobserve() {}
    disconnect() {}
  });
  try {
    const client = createMockAgentUi({ state: "connected" });
    const send = vi.spyOn(client, "send");
    const { user } = renderWithProviders(
      <AgentProvider client={client} isAdmin><ComingUpCard /></AgentProvider>,
    );
    const bill = await screen.findByRole("link", { name: "City Power" });
    await user.click(screen.getByRole("button", { name: "Ask Agent" }));
    await user.click(bill);
    const text = await screen.findByRole("textbox", { name: "Your message" });
    await user.type(text, "What is this bill?");
    await user.keyboard("{Control>}{Enter}{/Control}");
    await waitFor(() => expect(send).toHaveBeenCalledWith(expect.objectContaining({
      anchors: [{ kind: "schedule_item", schedule_id: "s-1", occurrence_date: "2026-12-05" }],
    })));
  } finally {
    vi.unstubAllGlobals();
  }
});

it("glows for an occurrence moved by an agent and for a changed figure from its parent schedule", async () => {
  let due = "2026-12-10";
  // The card's read of /transactions subscribes on /live (#1331).
  const live = new FakeLive();
  live.bodies.set("/transactions", { due });
  routeOverview({
    accounts: [checking],
    schedules: [schedule({ id: "s-1" })],
    over: {
      "GET /transactions": async () => {
        await live.liveGet("/transactions");
        return ok({ total: 1, items: [expected(1, due, { payee: "City Power", schedule_id: "s-1" })] });
      },
    },
  });
  live.install();
  const bounds = vi.spyOn(HTMLElement.prototype, "getBoundingClientRect")
    .mockReturnValue(new DOMRect(16, 16, 200, 24));
  const view = renderWithProviders(
    <AgentProvider client={createMockAgentUi({ state: "connected" })} isAdmin live><ComingUpCard /></AgentProvider>,
  );
  try {
    const list = await screen.findByRole("list", { name: "Expected transactions" });
    const row = within(list).getByRole("listitem");
    expect(row).toHaveTextContent("Dec 10");
    expect(row).not.toHaveAttribute("data-agent-live");
    await act(async () => live.open());
    await waitFor(() => expect(live.socket.sent).toHaveLength(1));

    due = "2026-12-11";
    live.bodies.set("/transactions", { due });
    await act(async () => {
      live.changed({ entities: [{ type: "transaction", id: "e1" }], request_ids: ["request"] });
      live.push("/transactions");
    });
    await waitFor(() => expect(row).toHaveTextContent("Dec 11"));
    await waitFor(() => expect(row).toHaveAttribute("data-agent-live", "fade"));
    expect(within(row).getByText("Agent")).toBeInTheDocument();
    expect(row.querySelector("del")).toHaveTextContent("Dec 10");

    due = "2026-12-12";
    live.bodies.set("/transactions", { due });
    await act(async () => {
      live.changed({ entities: [{ type: "schedule", id: "s-1" }], request_ids: ["request"] });
      live.push("/transactions");
    });
    await waitFor(() => expect(row).toHaveTextContent("Dec 12"));
    await waitFor(() => expect(row).toHaveAttribute("data-agent-live", "fade-again"));
    expect(within(row).queryByText("Agent")).not.toBeInTheDocument();
  } finally {
    view.unmount();
    bounds.mockRestore();
    vi.unstubAllGlobals();
  }
});
