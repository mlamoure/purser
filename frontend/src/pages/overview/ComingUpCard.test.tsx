import { screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { components } from "../../api/schema";
import { apiMock, fail } from "../../test/api";
import { accountOut } from "../../test/fixtures";
import { renderWithProviders } from "../../test/render";
import { shownText, spokenText } from "../../test/a11y";
import { forecastOut, routeOverview, txRow } from "../../test/overview";
import { ComingUpCard } from "./ComingUpCard";

type ScheduleOut = components["schemas"]["ScheduleOut"];

const checking = accountOut({ id: "a-chk", name: "Checking", path: "assets.checking", type: "checking", balance: "1000.0000" });
const savings = accountOut({ id: "a-sav", name: "Savings", path: "assets.savings", type: "savings", balance: "500.0000" });

const expected = (n: number, date: string, over = {}) =>
  txRow({ id: `e${n}`, date, status: "expected", payee: `Payee ${n}`, amount: "-10.0000", ...over });

const schedule = (over: Partial<ScheduleOut>): ScheduleOut =>
  ({ id: "s-1", amount_type: "fixed", ...over }) as ScheduleOut;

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
        expected(3, "2026-12-10", { payee: "City Power", schedule_id: "s-est", amount: "-95.0000" }),
        // Read without an account, a transfer comes from its outgoing side, sized positive.
        expected(2, "2026-11-20", { is_transfer: true, payee: null, transfer_account_path: "assets.savings", amount: "200.0000" }),
        expected(1, "2026-11-18", { payee: "Northwind Payroll", amount: "2400.0000" }),
      ],
      schedules: [schedule({ id: "s-est", amount_type: "estimated" })],
      forecasts: { "a-chk": forecastOut("a-chk", "1000.00", [["2026-11-20", "800.00"], ["2026-12-01", "3200.00"]]) },
    });
    renderWithProviders(<ComingUpCard />);

    const card = await screen.findByRole("region", { name: "Coming up" });
    const list = await within(card).findByRole("list", { name: "Expected transactions" });
    const rows = within(list).getAllByRole("listitem");
    expect(rows.map((r) => r.firstChild?.textContent)).toEqual(["Nov 18", "Nov 20", "Dec 10"]);
    const pay = within(rows[0]).getByRole("link", { name: "Northwind Payroll" });
    // A plan opens in its register's Upcoming view (#1186).
    expect(pay).toHaveAttribute("href", "/accounts/a-chk?status=upcoming&transaction=e1");
    expect(within(rows[0]).getByText("+$2,400.00")).toHaveClass("text-success");
    expect(within(rows[1]).getByRole("link", { name: "Transfer to Savings" })).toBeInTheDocument();
    expect(within(rows[1]).getByText("Checking")).toBeInTheDocument();
    expect(within(rows[1]).getByText("-$200.00")).not.toHaveClass("text-success");
    expect(await within(rows[2]).findByText("estimated")).toHaveClass("sr-only");
    expect(spokenText(rows[2])).toContain("estimated −$95.00");
    expect(shownText(rows[2])).toContain("≈ −$95.00");

    expect(transactionCalls()[0]).toEqual({ status: ["expected"], start: "2026-11-17", end: "2026-12-17", limit: 8 });
    expect(await within(card).findByText("Checking stays above $800.00 for the next 30 days.")).toBeInTheDocument();
    // The forecast line opens the account's forecast (#1144).
    expect(within(card).getByRole("link", { name: "Checking stays above $800.00 for the next 30 days." })).toHaveAttribute(
      "href",
      "/accounts/a-chk?forecast=30",
    );
    expect(within(card).getByRole("link", { name: "Bills & income" })).toHaveAttribute("href", "/schedules");
    // Savings is not a checking account: no forecast read for it.
    expect(apiMock.GET).not.toHaveBeenCalledWith("/forecast", { params: { query: { account: "a-sav", days: 30 } } });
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
      schedules: [schedule({ id: "s-card", amount_type: "estimated" })],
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
      forecasts: {
        "a-chk": forecastOut("a-chk", "1000.00", [["2026-11-25", "150.00"]], { min_balance: "250.00" }),
      },
    });
    renderWithProviders(<ComingUpCard />);
    const line = await screen.findByText(/falls to/);
    expect(line).toHaveTextContent("Checking falls to $150.00 on Nov 25, 2026, below its minimum balance of $250.00.");
    expect(line.closest("p")).toHaveClass("text-warning");
    expect(line.closest("a")).toHaveAttribute("href", "/accounts/a-chk?forecast=30");
  });

  it("warns when checking falls below zero", async () => {
    routeOverview({
      accounts: [checking],
      forecasts: { "a-chk": forecastOut("a-chk", "100.00", [["2026-11-25", "-40.00"], ["2026-11-30", "900.00"]]) },
    });
    renderWithProviders(<ComingUpCard />);
    expect(await screen.findByText(/falls to/)).toHaveTextContent("Checking falls to -$40.00 on Nov 25, 2026, below zero.");
  });

  it("names two checking accounts at most", async () => {
    const three = [1, 2, 3].map((n) =>
      accountOut({ id: `a-${n}`, name: `Checking ${n}`, path: `assets.checking${n}`, type: "checking", balance: "10.0000" }),
    );
    routeOverview({
      accounts: three,
      forecasts: Object.fromEntries(three.map((a) => [a.id, forecastOut(a.id, "10.00", [])])),
    });
    renderWithProviders(<ComingUpCard />);
    expect(await screen.findByText(/Checking 2 stays above/)).toBeInTheDocument();
    expect(screen.getByText(/Checking 1 stays above/)).toBeInTheDocument();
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

  it("shows a failed read as an error", async () => {
    routeOverview({ over: { "GET /transactions": fail(500, "database unavailable") } });
    renderWithProviders(<ComingUpCard />);
    expect(await screen.findByText("Could not load expected transactions: database unavailable")).toBeInTheDocument();
  });
});
