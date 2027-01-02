import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { useLocation } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import { AgentProvider } from "../agent-ui/AgentProvider";
import { createMockAgentUi } from "../agent-ui/testClient";
import { apiMock, fail, mockApi, ok, type CallInit } from "../test/api";
import { accountOut, brief, tagOut } from "../test/fixtures";
import { renderWithProviders } from "../test/render";
import { moneySign, negateMoney, percentOf, sumMoney } from "../lib/money";
import type { SpendingChart, SpendingGroup, SpendingSummary } from "./spending/summary";
import Spending from "./Spending";

// The ledger day is 2026-11-17 (setup.ts DEFAULT_CLOCK): this month is
// November 1-17, compared with October 1-17.

type Query = {
  group_by?: string;
  start?: string;
  end?: string;
  category?: string;
  rollup?: boolean;
  limit?: number;
  include_accounts?: string[];
  exclude_account_types?: string[];
  tag?: string;
};

const group = (key: string, name: string, total: string, extra: Partial<SpendingGroup> = {}): SpendingGroup => ({
  key,
  name,
  path: key,
  has_children: false,
  total,
  transaction_count: 1,
  share_pct: null,
  previous: null,
  change: null,
  tag: null,
  ...extra,
});

const payee = (name: string, total: string, extra: Partial<SpendingGroup> = {}): SpendingGroup => ({
  ...group(name, name, total),
  path: null,
  ...extra,
});

function summary(query: Query, groups: SpendingGroup[], grandTotal: string, more: Partial<SpendingSummary> = {}): SpendingSummary {
  return {
    group_by: (query.group_by ?? "category") as SpendingSummary["group_by"],
    start: query.start ?? null,
    end: query.end ?? null,
    category: query.category ?? null,
    rollup: query.rollup ?? false,
    groups,
    grand_total: grandTotal,
    group_count: groups.length,
    truncated: false,
    tag: null,
    no_tag: null,
    overlap: null,
    ...more,
  };
}

const NOV = { start: "2026-11-01", end: "2026-11-17" };
const OCT = { start: "2026-10-01", end: "2026-10-17" };

const CURRENT = [
  group("expenses.housing", "Housing", "1850.00"),
  group("expenses.groceries", "Groceries", "251.35"),
  group("expenses.dining", "Dining", "86.45", { has_children: true }),
];
const PREVIOUS = [
  group("expenses.housing", "Housing", "1850.00"),
  group("expenses.groceries", "Groceries", "269.55"),
  group("expenses.dining", "Dining", "21.95", { has_children: true }),
];
const MONTHS = [
  group("2026-08", "2026-08", "2050.00"),
  group("2026-10", "2026-10", "2410.00"),
  group("2026-11", "2026-11", "2187.80"),
];

/** The page's answers by query; `overrides` replaces any of them. */
function answer(q: Query, overrides: Partial<Record<string, (q: Query) => SpendingSummary>> = {}): SpendingSummary {
  const same = (r: { start: string; end: string }) => q.start === r.start && q.end === r.end;
  let key: string;
  if (!q.start) key = "anything";
  else if (q.group_by === "tag") key = "tags";
  else if (q.group_by === "category" && q.tag && !q.category && !same(OCT)) key = "ofTag";
  else if (q.category === "income") key = same(NOV) ? "income" : "incomeBefore";
  else if (q.group_by === "month") key = "months";
  else if (q.group_by === "payee") key = "payees";
  else if (q.category === "expenses.dining") key = "dining";
  else if (same(NOV)) key = "current";
  else if (same(OCT)) key = "previous";
  else key = "other";
  const override = overrides[key];
  if (override) return override(q);
  switch (key) {
    case "anything":
      return summary(q, CURRENT.slice(0, 1), "1850.00", { group_count: 3, truncated: true });
    case "income":
    case "incomeBefore":
      return summary(q, [group("income.salary", "Salary", "-4800.00")], "-4800.00");
    case "months":
      return summary(q, MONTHS, "6647.80");
    case "payees":
      return summary(
        q,
        [
          payee("Corner Grocer", "251.35", { share_pct: 11, previous: "200.00", change: "51.35" }),
          payee("Bistro Nine", "80.20", { share_pct: 4, previous: "0", change: "80.20" }),
          // The earlier list was cut short: what this group was is unknown.
          payee("(none)", "6.25", { share_pct: 0 }),
        ],
        "2187.80",
        { group_count: 5, truncated: true },
      );
    case "dining":
      return summary(
        q,
        [group("expenses.dining.restaurants", "Restaurants", "80.20"), group("expenses.dining.coffee", "Coffee", "6.25")],
        "86.45",
      );
    case "current":
      return summary(q, CURRENT, "2187.80");
    case "previous":
      return summary(q, PREVIOUS, "2141.50");
    default:
      // Other ranges (the chart's category picker, a chosen month): the same
      // categories as this month.
      return summary(q, CURRENT, "2187.80");
  }
}

type ChartQuery = Query & { previous_start?: string; previous_end?: string };

/** A stand-in for the server's spending chart read (#1333), made from the
 * same summaries: the shares, the rest and each change from the period
 * before, as the server works them out. */
function chartAnswer(q: ChartQuery, overrides: Parameters<typeof answer>[1]): SpendingChart {
  const scope = { include_accounts: q.include_accounts, exclude_account_types: q.exclude_account_types };
  const now = answer({ group_by: "category", rollup: true, start: q.start, end: q.end, limit: q.limit, ...scope }, overrides);
  const income = negateMoney(answer({ category: "income", start: q.start, end: q.end, ...scope }, overrides).grand_total);
  const before = q.previous_start
    ? answer({ group_by: "category", rollup: true, start: q.previous_start, end: q.previous_end, ...scope }, overrides)
    : null;
  const incomeBefore = q.previous_start
    ? negateMoney(answer({ category: "income", start: q.previous_start, end: q.previous_end, ...scope }, overrides).grand_total)
    : null;
  const less = (a: string, b: string) => sumMoney([a, negateMoney(b)]);
  const left = less(income, now.grand_total);
  const leftBefore = before && incomeBefore ? less(incomeBefore, before.grand_total) : null;
  return {
    start: q.start!,
    end: q.end!,
    previous_start: q.previous_start ?? null,
    previous_end: q.previous_end ?? null,
    tag: null,
    total: now.grand_total,
    group_count: now.group_count,
    bars: now.groups.map((g) => {
      const earlier = before ? (before.groups.find((b) => b.key === g.key)?.total ?? "0") : null;
      return {
        key: g.key,
        name: g.name,
        has_children: g.has_children,
        total: g.total,
        share_pct: percentOf(g.total, now.grand_total),
        transaction_count: g.transaction_count,
        previous: earlier,
        change: earlier != null ? less(g.total, earlier) : null,
      };
    }),
    everything_else: null,
    tiles: {
      spending: now.grand_total,
      income,
      left_over: left,
      left_over_pct: moneySign(income) > 0 && moneySign(left) >= 0 ? percentOf(left, income) : null,
      previous:
        before && incomeBefore && leftBefore
          ? {
              spending: before.grand_total,
              income: incomeBefore,
              left_over: leftBefore,
              spending_change: less(now.grand_total, before.grand_total),
              income_change: less(income, incomeBefore),
              left_over_change: less(left, leftBefore),
            }
          : null,
    },
    balance_adjustments: now.balance_adjustments ?? null,
  };
}

function routeSummary(overrides: Parameters<typeof answer>[1] = {}) {
  mockApi({
    "GET /spending/summary": (init: CallInit) => ok(answer((init.params?.query ?? {}) as Query, overrides)),
    "GET /charts/spending": (init: CallInit) => ok(chartAnswer((init.params?.query ?? {}) as ChartQuery, overrides)),
  });
}

/** The queries the page sent to the spending chart read. */
const chartQueries = (): ChartQuery[] =>
  apiMock.GET.mock.calls
    .filter(([path]) => path === "/charts/spending")
    .map(([, init]) => ((init as CallInit | undefined)?.params?.query ?? {}) as ChartQuery);

/** The queries the page sent to GET /spending/summary. */
const summaryQueries = (): Query[] =>
  apiMock.GET.mock.calls
    .filter(([path]) => path === "/spending/summary")
    .map(([, init]) => ((init as CallInit | undefined)?.params?.query ?? {}) as Query);

function Address() {
  const { pathname, search } = useLocation();
  return <output data-testid="address">{pathname + search}</output>;
}

function renderPage(route = "/spending") {
  return renderWithProviders(
    <>
      <Spending />
      <Address />
    </>,
    { route },
  );
}

/** The page's subtitle: the period in words. */
const subtitle = () => screen.getByRole("heading", { level: 1 }).nextElementSibling?.textContent;

const address = () => screen.getByTestId("address").textContent ?? "";
const search = () => new URLSearchParams(address().split("?")[1] ?? "");

describe("Spending", () => {
  it("shows income, spending and left over with the change from the period before", async () => {
    routeSummary();
    renderPage();
    expect(await screen.findByRole("heading", { level: 1, name: "Spending" })).toBeInTheDocument();
    expect(subtitle()).toBe("November 1 to November 17, 2026");

    const income = await screen.findByRole("region", { name: "Income" });
    expect(within(income).getByText("$4,800.00")).toBeInTheDocument();
    expect(within(income).getByText("the same as October")).toBeInTheDocument();
    const spending = screen.getByRole("region", { name: "Spending" });
    expect(within(spending).getByText("$2,187.80")).toBeInTheDocument();
    expect(within(spending).getByText("$46.30 more than October")).toBeInTheDocument();
    const left = screen.getByRole("region", { name: "Left over" });
    expect(within(left).getByText("+$2,612.20")).toHaveClass("text-success");
    expect(within(left).getByText("54% of income · $46.30 less than October")).toBeInTheDocument();

    // One chart read for the tiles and the categories: this period and the one before.
    const queries = chartQueries();
    expect(queries).toContainEqual({ ...NOV, previous_start: OCT.start, previous_end: OCT.end, limit: 200 });
    expect(new Set(queries.map((q) => JSON.stringify(q))).size).toBe(1);
  });

  it("names balance adjustments beside the tiles, never in them", async () => {
    routeSummary({
      current: (q) =>
        summary(q, CURRENT, "2187.80", {
          balance_adjustments: {
            category: "expenses.reconciliation_adjustments",
            total: "12.34",
            transaction_count: 2,
          },
        }),
    });
    renderPage();
    const spending = await screen.findByRole("region", { name: "Spending" });
    expect(within(spending).getByText("$2,187.80")).toBeInTheDocument();
    expect(screen.getByTestId("balance-adjustments")).toHaveTextContent(
      "Balance adjustments, not counted as spending: $12.34 (2 transactions)",
    );
  });

  it("shows no balance adjustments line when there are none", async () => {
    routeSummary();
    renderPage();
    await screen.findByRole("region", { name: "Spending" });
    expect(screen.queryByTestId("balance-adjustments")).not.toBeInTheDocument();
  });

  it("keeps the period in the address and changes it from the picker", async () => {
    routeSummary();
    const { user } = renderPage();
    await screen.findByRole("region", { name: "Income" });

    await user.selectOptions(screen.getByRole("combobox", { name: "Period" }), "Last month");
    expect(search().get("period")).toBe("last-month");
    expect(subtitle()).toBe("October 2026");
    await waitFor(() =>
      expect(chartQueries()).toContainEqual(expect.objectContaining({ start: "2026-10-01", end: "2026-10-31" })),
    );
    expect(await screen.findAllByText(/(as|than) September$/)).not.toHaveLength(0);

    await user.selectOptions(screen.getByRole("combobox", { name: "Period" }), "This year");
    expect(search().get("period")).toBe("this-year");
    expect(subtitle()).toBe("January 1 to November 17, 2026");
  });

  it("takes custom dates and opens a custom period from the address", async () => {
    routeSummary();
    const { user } = renderPage();
    await screen.findByRole("region", { name: "Income" });

    await user.selectOptions(screen.getByRole("combobox", { name: "Period" }), "Custom dates");
    expect(search().get("period")).toBe("custom");
    expect(search().get("start")).toBe("2026-11-01");
    const from = screen.getByLabelText("From");
    const to = screen.getByLabelText("To");
    expect(to).toHaveValue("2026-11-17");

    fireEvent.change(from, { target: { value: "2026-09-10" } });
    expect(search().get("start")).toBe("2026-09-10");
    expect(subtitle()).toBe("September 10 to November 17, 2026");

    // A backwards range is not applied.
    fireEvent.change(to, { target: { value: "2026-09-01" } });
    expect(screen.getByRole("alert")).toHaveTextContent("The first day is after the last day.");
    expect(search().get("end")).toBe("2026-11-17");
  });

  it("uses the arrows to step months and preserves the chart category and account filters", async () => {
    routeSummary();
    const { user } = renderPage("/spending?chart=expenses.dining&exclude_account_types=brokerage");
    const back = await screen.findByRole("button", { name: "Previous period" });
    const next = screen.getByRole("button", { name: "Next period" });
    expect(next).toBeDisabled();
    await user.click(back);
    expect(subtitle()).toBe("October 2026");
    await user.click(back);
    expect(subtitle()).toBe("September 2026");
    expect(search().get("period_start")).toBe("2026-09-01");
    expect(search().get("chart")).toBe("expenses.dining");
    expect(search().get("exclude_account_types")).toBe("brokerage");

    await user.click(next);
    expect(subtitle()).toBe("October 2026");
    await user.click(next);
    expect(subtitle()).toBe("November 1 to November 17, 2026");
    expect(next).toBeDisabled();
    expect(search().has("period_start")).toBe(false);
  });

  it("steps custom dates by their inclusive length and updates both inputs", async () => {
    routeSummary();
    const { user } = renderPage("/spending?period=custom&start=2026-10-22&end=2026-11-03");
    const next = await screen.findByRole("button", { name: "Next period" });
    await user.click(next);
    expect(screen.getByLabelText("From")).toHaveValue("2026-11-04");
    expect(screen.getByLabelText("To")).toHaveValue("2026-11-16");
    await user.click(next);
    expect(screen.getByLabelText("From")).toHaveValue("2026-11-17");
    expect(screen.getByLabelText("To")).toHaveValue("2026-11-29");
    expect(next).toBeDisabled();
    await user.click(screen.getByRole("button", { name: "Previous period" }));
    expect(subtitle()).toBe("November 4 to November 16, 2026");
  });

  it("opens a whole custom month from a link", async () => {
    routeSummary();
    renderPage("/spending?period=custom&start=2026-03-01&end=2026-03-31");
    expect(await screen.findByRole("combobox", { name: "Period" })).toHaveValue("custom");
    expect(subtitle()).toBe("March 2026");
    expect(await screen.findAllByText(/(as|than) February$/)).not.toHaveLength(0);
    expect(chartQueries()).toContainEqual(
      expect.objectContaining({ previous_start: "2026-02-01", previous_end: "2026-02-28" }),
    );
  });

  it("draws a bar per month with the period's month marked and a table of the numbers", async () => {
    routeSummary();
    renderPage();
    const chart = await screen.findByRole("group", { name: "Spending by month, December 2025 to November 2026" });
    const bars = within(chart).getAllByRole("button");
    expect(bars).toHaveLength(12);
    const november = within(chart).getByRole("button", { name: "November 2026: $2,187.80" });
    expect(november).toHaveAttribute("aria-current", "true");
    expect(screen.queryByText("Select a month to open it")).toBeNull();
    expect(within(chart).getByRole("button", { name: "October 2026: $2,410.00" })).not.toHaveAttribute("aria-current");
    // The tallest month fills the plot; a month without spending is empty.
    expect(screen.getByTestId("bar-2026-10")).toHaveStyle({ height: "100%" });
    expect(within(chart).getByRole("button", { name: "January 2026: $0.00" })).toBeInTheDocument();

    const table = screen.getByRole("table", { name: "Spending by month" });
    expect(within(table).getAllByRole("row")).toHaveLength(13);
    expect(within(table).getByRole("row", { name: "August 2026 $2,050.00" })).toBeInTheDocument();

    expect(summaryQueries()).toContainEqual({
      group_by: "month",
      start: "2025-12-01",
      end: "2026-11-17",
      category: "expenses",
      limit: 12,
    });
  });

  it.each([
    { positive: "75.00", height: "25%", baseline: "clamp(2px, 75%, 100% - 2px)", total: "50.00", shown: "$50.00" },
    { positive: "0.00", height: "100%", baseline: "0%", total: "-25.00", shown: "-$25.00" },
  ])("draws signed refunds below zero with a positive month of $positive", async ({ positive, height, baseline, total, shown }) => {
    const periodTotal = (q: Query) => summary(q, [group("expenses.dining", "Dining", total)], total);
    routeSummary({
      current: periodTotal,
      other: periodTotal,
      months: (q) => summary(q, [group("2026-10", "2026-10", positive), group("2026-11", "2026-11", "-25.00")], total),
    });
    renderPage("/spending?period=custom&start=2026-10-01&end=2026-11-17");
    const chart = await screen.findByRole("group", { name: /by month/ });
    expect(within(chart).getByRole("button", { name: "November 2026: -$25.00" })).toBeInTheDocument();
    expect(screen.getByTestId("spending-zero-line").style.top).toBe(baseline);
    const bar = screen.getByTestId("bar-2026-11");
    expect(bar).toHaveStyle({ height });
    expect(bar.style.top).toBe(baseline);
    expect(bar).not.toHaveClass("-translate-y-full");
    expect(screen.getByTestId("bar-2026-10")).toHaveClass("-translate-y-full");
    expect(within(screen.getByRole("table", { name: "Spending by month" }))
      .getByRole("row", { name: "November 2026 -$25.00" })).toBeInTheDocument();
    expect(within(await screen.findByRole("region", { name: "Spending" })).getByText(shown)).toBeInTheDocument();
  });

  it("opens a month from its bar", async () => {
    routeSummary();
    const { user } = renderPage();
    const chart = await screen.findByRole("group", { name: /by month/ });

    await user.click(within(chart).getByRole("button", { name: "October 2026: $2,410.00" }));
    expect(search().get("period")).toBe("last-month");

    await user.click(screen.getByRole("button", { name: "August 2026: $2,050.00" }));
    expect(search().get("period")).toBe("custom");
    expect(search().get("start")).toBe("2026-08-01");
    expect(search().get("end")).toBe("2026-08-31");
    expect(subtitle()).toBe("August 2026");
  });

  it("keeps account filters across figures, category drills, transaction links and period changes", async () => {
    routeSummary();
    const card = accountOut({ id: "card-id", name: "Example Rewards" });
    mockApi({ "GET /accounts": ok([card, accountOut({ id: "category-id", is_virtual: true })]) });
    const { user } = renderPage();

    await user.click(await screen.findByRole("button", { name: "Account filters" }));
    const filters = screen.getByRole("dialog", { name: "Account filters" });
    await user.click(within(filters).getByRole("checkbox", { name: "Exclude Brokerage" }));
    await user.click(await within(filters).findByRole("checkbox", { name: "Limit to selected accounts" }));
    expect(search().getAll("include_accounts")).toEqual([""]);
    await waitFor(() => expect(summaryQueries()).toContainEqual(expect.objectContaining({ include_accounts: [""] })));
    await user.click(within(filters).getByRole("checkbox", { name: "Include Example Rewards" }));
    expect(search().getAll("include_accounts")).toEqual([card.id]);
    await user.keyboard("{Escape}");

    const scope = { include_accounts: [card.id], exclude_account_types: ["brokerage"] };
    await waitFor(() => {
      expect(summaryQueries()).toContainEqual(expect.objectContaining({ ...scope, group_by: "month" }));
      expect(chartQueries()).toContainEqual(
        expect.objectContaining({ ...scope, ...NOV, previous_start: OCT.start, previous_end: OCT.end }),
      );
    });
    await user.click(await screen.findByRole("button", { name: "Dining" }));
    const link = await screen.findByRole("link", { name: "View transactions for Restaurants" });
    const linkFilters = new URLSearchParams(link.getAttribute("href")?.split("?")[1]);
    expect(linkFilters.get("category")).toBe("expenses.dining.restaurants");
    expect(linkFilters.getAll("include_accounts")).toEqual(scope.include_accounts);
    expect(linkFilters.getAll("exclude_account_types")).toEqual(scope.exclude_account_types);
    expect(summaryQueries()).toContainEqual(expect.objectContaining({ ...scope, ...NOV, category: "expenses.dining" }));

    await user.selectOptions(screen.getByRole("combobox", { name: "Period" }), "Last month");
    expect(search().getAll("include_accounts")).toEqual(scope.include_accounts);
    expect(search().getAll("exclude_account_types")).toEqual(scope.exclude_account_types);
    await user.click(screen.getByRole("button", { name: "Account filters active" }));
    await user.click(screen.getByRole("button", { name: "Reset filters" }));
    expect(search().has("include_accounts")).toBe(false);
    expect(search().has("exclude_account_types")).toBe(false);
    expect(search().get("period")).toBe("last-month");
  });

  it("narrows the chart to one category", async () => {
    routeSummary();
    const { user } = renderPage();
    const picker = await screen.findByRole("combobox", { name: "Category shown in the chart" });
    await screen.findByRole("option", { name: "Dining" });

    await user.selectOptions(picker, "Dining");
    expect(search().get("chart")).toBe("expenses.dining");
    expect(await screen.findByRole("group", { name: /^Dining by month/ })).toBeInTheDocument();
    expect(summaryQueries()).toContainEqual(expect.objectContaining({ group_by: "month", category: "expenses.dining" }));

    await user.selectOptions(picker, "All spending");
    expect(search().has("chart")).toBe(false);
  });

  it("lists categories largest first, with shares, changes and links to their transactions", async () => {
    routeSummary();
    renderPage();
    const list = await screen.findByRole("list", { name: "Spending by category" });
    const rows = within(list).getAllByRole("listitem");
    expect(rows.map((r) => r.textContent)).toEqual([
      expect.stringContaining("Housing"),
      expect.stringContaining("Groceries"),
      expect.stringContaining("Dining"),
    ]);
    expect(within(rows[0]).getByText("85% · the same as October")).toBeInTheDocument();
    expect(within(rows[1]).getByText("11% · $18.20 less than October")).toBeInTheDocument();
    expect(within(rows[2]).getByText("4% · $64.50 more than October")).toBeInTheDocument();
    expect(within(rows[0]).getByRole("link", { name: "View transactions for Housing" })).toHaveAttribute(
      "href",
      "/transactions?category=expenses.housing&start=2026-11-01&end=2026-11-17",
    );
    expect(screen.getByRole("link", { name: "View transactions for all spending" })).toHaveAttribute(
      "href",
      "/transactions?category=expenses&start=2026-11-01&end=2026-11-17",
    );
  });

  it("opens a category with sub-categories in place", async () => {
    routeSummary();
    const { user } = renderPage();
    const dining = await screen.findByRole("button", { name: "Dining" });
    expect(dining).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByRole("button", { name: "Housing" })).not.toBeInTheDocument();

    await user.click(dining);
    expect(dining).toHaveAttribute("aria-expanded", "true");
    const subs = await screen.findByRole("list", { name: "Dining sub-categories" });
    expect(within(subs).getByText("Restaurants")).toBeInTheDocument();
    expect(within(subs).getByText("$6.25")).toBeInTheDocument();
    expect(within(subs).getByRole("link", { name: "View transactions for Coffee" })).toHaveAttribute(
      "href",
      "/transactions?category=expenses.dining.coffee&start=2026-11-01&end=2026-11-17",
    );
    expect(summaryQueries()).toContainEqual(
      expect.objectContaining({ group_by: "category", rollup: true, category: "expenses.dining", ...NOV }),
    );

    await user.click(dining);
    expect(screen.queryByRole("list", { name: "Dining sub-categories" })).not.toBeInTheDocument();
  });

  it("names the parent's own rows in an opened category", async () => {
    routeSummary({
      dining: (q) =>
        summary(q, [group("expenses.dining", "Dining", "50.00"), group("expenses.dining.coffee", "Coffee", "36.45")], "86.45"),
    });
    const { user } = renderPage();
    await user.click(await screen.findByRole("button", { name: "Dining" }));
    const subs = await screen.findByRole("list", { name: "Dining sub-categories" });
    expect(within(subs).getByText("Dining (not in a sub-category)")).toBeInTheDocument();
    expect(within(subs).getAllByRole("link")).toHaveLength(1);
  });

  it("lists payees, says how many more there are, and links each to its transactions", async () => {
    routeSummary();
    const { user } = renderPage();
    await user.click(await screen.findByRole("button", { name: "Payees" }));
    expect(search().get("view")).toBe("payees");
    expect(screen.getByRole("button", { name: "Payees" })).toHaveAttribute("aria-pressed", "true");

    const list = await screen.findByRole("list", { name: "Spending by payee" });
    expect(within(list).getAllByRole("listitem")).toHaveLength(3);
    expect(within(list).getByRole("link", { name: "View transactions for Corner Grocer" })).toHaveAttribute(
      "href",
      "/transactions?payee=Corner+Grocer&start=2026-11-01&end=2026-11-17",
    );
    expect(within(list).getByText("11% · $51.35 more than October")).toBeInTheDocument();
    // Nothing in October: new this period.
    expect(within(list).getByText("4% · $80.20 more than October")).toBeInTheDocument();
    // Rows without a payee are one group with no payee to filter by. A
    // change the server does not know is not shown.
    const none = within(list).getByText("No payee").closest("li")!;
    expect(within(none).getByText("<1%")).toBeInTheDocument();
    expect(within(none).queryByText(/October/)).not.toBeInTheDocument();
    expect(within(list).getAllByRole("link")).toHaveLength(2);
    expect(screen.getByText("The 3 largest payees are shown; 2 more are in the total.")).toBeInTheDocument();
    // One read: the shares and changes are the server's, nothing is fetched
    // to work them out.
    expect(summaryQueries().filter((q) => q.group_by === "payee")).toEqual([
      { group_by: "payee", limit: 50, ...NOV, previous_start: OCT.start, previous_end: OCT.end },
    ]);
  });

  it("opens on payees from the address", async () => {
    routeSummary();
    renderPage("/spending?view=payees");
    expect(await screen.findByRole("list", { name: "Spending by payee" })).toBeInTheDocument();
  });

  describe("by tag (#1728)", () => {
    const TRIP = tagOut("Maine trip", { color: "blue" });
    const WORK = tagOut("Work expense", { color: "amber" });
    const ofTag = (tag: typeof TRIP, total: string, extra: Partial<SpendingGroup> = {}): SpendingGroup => ({
      ...group(tag.id, tag.name, total),
      path: null,
      tag: brief(tag),
      ...extra,
    });
    const compared = (q: Query) =>
      summary(
        q,
        [ofTag(TRIP, "691.80", { share_pct: 32, transaction_count: 6 }), ofTag(WORK, "412.00", { share_pct: 19 })],
        "2187.80",
        {
          no_tag: { total: "1496.00", share_pct: 68, previous: null, change: null },
          overlap: { transaction_count: 1, most_tags: 2, total: "412.00" },
        },
      );
    const route = (overrides: Parameters<typeof answer>[1] = {}) => {
      routeSummary({
        tags: compared,
        ofTag: (q) =>
          summary(
            q,
            [group("expenses.travel", "Travel", "412.00", { has_children: true }), group("expenses.fuel", "Fuel", "279.80")],
            "691.80",
          ),
        ...overrides,
      });
      mockApi({ "GET /tags": ok([TRIP, WORK]) });
    };
    const hrefOf = (link: HTMLElement) => {
      const [path, query] = (link.getAttribute("href") ?? "").split("?");
      return { path, ...Object.fromEntries(new URLSearchParams(query)) };
    };
    const menu = () => screen.getByRole("combobox", { name: "Tag" });

    it("compares the tags, then what has none, each with its transactions", async () => {
      route();
      const { user } = renderPage();
      await user.click(await screen.findByRole("button", { name: "Tags" }));
      expect(search().get("view")).toBe("tags");
      const rows = within(await screen.findByRole("list", { name: "Spending by tag" })).getAllByRole("listitem");
      expect(rows.map((r) => r.textContent)).toEqual([
        "Maine trip32% · 6 transactions$691.80View transactions",
        "Work expense19% · 1 transaction$412.00View transactions",
        "No tag68%$1,496.00View transactions",
      ]);
      const here = { path: "/transactions", category: "expenses", ...NOV };
      expect(hrefOf(within(rows[0]).getByRole("link"))).toEqual({ ...here, tag: TRIP.id });
      expect(hrefOf(within(rows[2]).getByRole("link"))).toEqual({ ...here, untagged: "true" });
      expect(hrefOf(screen.getByRole("link", { name: "View transactions for all spending" }))).toEqual(here);
      // The overlap is the server's, and the page adds nothing up.
      expect(screen.getByText("1 transaction has two tags, so the rows add up to $412.00 more than the total.")).toBeInTheDocument();
      expect(summaryQueries().filter((q) => q.group_by === "tag")).toEqual([{ group_by: "tag", limit: 200, ...NOV }]);
    });

    it("opens a tag to its categories, which stay that tag's all the way down", async () => {
      route({
        other: (q) => summary(q, [group("expenses.travel.hotels", "Hotels", "412.00")], "412.00"),
      });
      const { user } = renderPage("/spending?view=tags");
      await user.click(await screen.findByRole("button", { name: "Maine trip" }));
      const categories = await screen.findByRole("list", { name: "Maine trip categories" });
      expect(hrefOf(within(categories).getByRole("link", { name: "View transactions for Maine trip, Fuel" }))).toEqual({
        path: "/transactions", category: "expenses.fuel", tag: TRIP.id, ...NOV,
      });
      await user.click(within(categories).getByRole("button", { name: "Travel" }));
      await screen.findByRole("list", { name: "Travel sub-categories" });
      const asked = { group_by: "category", rollup: true, limit: 200, tag: TRIP.id, ...NOV };
      expect(summaryQueries()).toContainEqual(asked);
      expect(summaryQueries()).toContainEqual({ ...asked, category: "expenses.travel" });
    });

    it.each([
      [{ transaction_count: 3, most_tags: 2, total: "90.00" }, "3 transactions have two tags, so the rows add up to $90.00 more than the total."],
      [{ transaction_count: 2, most_tags: 3, total: "55.10" }, "2 transactions have two or more tags, so the rows add up to $55.10 more than the total."],
    ])("says what counts more than once: %o", async (overlap, words) => {
      route({ tags: (q) => ({ ...compared(q), overlap }) });
      renderPage("/spending?view=tags");
      expect(await screen.findByText(words)).toBeInTheDocument();
    });

    it("draws no rest and no note when there is none", async () => {
      route({
        tags: (q) => summary(q, [ofTag(TRIP, "20.00")], "20.00", { no_tag: { total: "0", share_pct: 0, previous: null, change: null } }),
      });
      renderPage("/spending?view=tags");
      await screen.findByRole("list", { name: "Spending by tag" });
      expect(screen.queryByText("No tag")).not.toBeInTheDocument();
      expect(screen.queryByText(/two tags/)).not.toBeInTheDocument();
    });

    it("makes the whole page one tag's report from All tags", async () => {
      route();
      const { user } = renderPage("/spending?view=tags&chart=expenses.dining");
      await within(await screen.findByRole("combobox", { name: "Tag" })).findByRole("option", { name: "Maine trip" });
      expect(menu()).toHaveDisplayValue("All tags");
      await user.selectOptions(menu(), "Maine trip");
      expect(search().get("tag")).toBe(TRIP.id);
      expect(subtitle()).toBe("Maine trip November 1 to November 17, 2026");

      // It opens on the categories, as the screen for one tag does.
      const list = await screen.findByRole("list", { name: "Spending by category" });
      expect(hrefOf(within(list).getByRole("link", { name: "View transactions for Housing" }))).toEqual({
        path: "/transactions", category: "expenses.housing", tag: TRIP.id, ...NOV,
      });
      await waitFor(() => {
        expect(chartQueries()).toContainEqual(expect.objectContaining({ ...NOV, tag: TRIP.id }));
        expect(summaryQueries()).toContainEqual(expect.objectContaining({ group_by: "month", tag: TRIP.id }));
      });
      await user.click(screen.getByRole("button", { name: "Payees" }));
      await waitFor(() => expect(summaryQueries()).toContainEqual(expect.objectContaining({ group_by: "payee", tag: TRIP.id })));
      await user.click(screen.getByRole("button", { name: "Previous period" }));
      expect(search().get("tag")).toBe(TRIP.id);

      await user.selectOptions(menu(), "All tags");
      expect(search().has("tag")).toBe(false);
      expect(subtitle()).toBe("October 2026");
    });

    it("lists the tags that share an amount with the report's own, without a list they cannot give", async () => {
      route({ tags: (q) => ({ ...compared(q), tag: brief(TRIP), no_tag: null }) });
      renderPage(`/spending?view=tags&tag=${TRIP.id}`);
      const rows = within(await screen.findByRole("list", { name: "Spending by tag" })).getAllByRole("listitem");
      expect(rows).toHaveLength(2);
      expect(within(rows[0]).getByRole("button", { name: "Maine trip" })).toBeInTheDocument();
      expect(within(rows[0]).getByRole("link")).toBeInTheDocument();
      expect(within(rows[1]).queryByRole("button")).not.toBeInTheDocument();
      expect(within(rows[1]).queryByRole("link")).not.toBeInTheDocument();
    });

    it("tells an agent which tag the page is about, by name", async () => {
      route();
      mockApi({ "GET /agent-requests": ok([]), "GET /agent-requests/{id}": fail(404, "Request not found") });
      const client = createMockAgentUi({ state: "connected" });
      const send = vi.spyOn(client, "send");
      const { user } = renderWithProviders(
        <AgentProvider client={client} isAdmin><Spending /></AgentProvider>,
        { route: `/spending?tag=${TRIP.id}&period=last-month` },
      );
      await waitFor(() => expect(menu()).toHaveDisplayValue("Maine trip"));
      await user.click(screen.getByRole("button", { name: "Ask about this page" }));
      await user.type(screen.getByRole("textbox"), "What did it cost?");
      await user.keyboard("{Control>}{Enter}{/Control}");
      await waitFor(() => expect(send).toHaveBeenCalledWith(expect.objectContaining({
        view: { route: "/spending", filters: { period: "last-month", tag: "Maine trip" } },
      })));
    });

    it("takes the tag's name from a link, and says when the tag is gone", async () => {
      route();
      const { unmount } = renderPage("/spending?tag=maine+TRIP");
      await waitFor(() => expect(menu()).toHaveDisplayValue("Maine trip"));
      unmount();
      renderPage("/spending?tag=id-gone");
      expect(await screen.findByText("This tag no longer exists")).toBeInTheDocument();
      expect(menu()).toHaveDisplayValue("Deleted tag");
      expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    });
  });

  it("says so when the period has no spending", async () => {
    routeSummary({
      current: (q) => summary(q, [], "0"),
      months: (q) => summary(q, [], "0"),
      income: (q) => summary(q, [], "0"),
    });
    renderPage();
    expect(await screen.findByText("No spending in this period.")).toBeInTheDocument();
    expect(await screen.findByText("No spending in these months.")).toBeInTheDocument();
    expect(screen.queryByRole("group", { name: /by month/ })).not.toBeInTheDocument();
    const left = await screen.findByRole("region", { name: "Left over" });
    expect(within(left).getByText("$0.00")).toBeInTheDocument();
  });

  it("shows one plain empty state on an instance with no categorized spending", async () => {
    routeSummary({ anything: (q) => summary(q, [], "0") });
    renderPage();
    expect(await screen.findByText("No categorized spending yet")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Transactions" })).toHaveAttribute("href", "/transactions");
    expect(screen.queryByRole("region", { name: "Income" })).not.toBeInTheDocument();
  });

  it("reports a failed load", async () => {
    mockApi({ "GET /spending/summary": fail(500, "database unavailable"), "GET /charts/spending": fail(500, "database unavailable") });
    renderPage();
    expect(await screen.findByText("Could not load income and spending: database unavailable")).toBeInTheDocument();
    expect(await screen.findByText("Could not load spending by category: database unavailable")).toBeInTheDocument();
  });
});
