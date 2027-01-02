import { screen, waitFor, within } from "@testing-library/react";
import { Route, Routes, useLocation, useNavigate } from "react-router-dom";
import { describe, expect, it } from "vitest";
import type { components } from "../../api/schema";
import AccountRegister from "../../pages/AccountRegister";
import Transactions from "../../pages/Transactions";
import { apiMock, mockApi, ok, type CallInit, type Reply } from "../../test/api";
import { accountOut, balanceChartRoute } from "../../test/fixtures";
import { renderWithProviders } from "../../test/render";
import { RegisterTable } from "./RegisterTable";

type TransactionOut = components["schemas"]["TransactionOut"];

const row = (n: number, over: Partial<TransactionOut> = {}): TransactionOut => ({
  id: `tx-${n}`,
  date: "2026-11-12",
  payee: `Shop ${n}`,
  description: null,
  status: "posted",
  origin: "import",
  amount: "-1.0000",
  balance: "6654.0000",
  account_path: "assets.checking",
  category_path: "expenses.dining",
  transfer_account_path: null,
  is_transfer: false,
  has_linked_originals: false,
  transfer_editable: false,
  needs_review: false,
  schedule_id: null,
  schedule_pinned: false,
  split_lines: 0,
  split_unbacked: false,
  clearing_marked: false,
  securities_trade: false,
  securities_trade_locked: false,
  balance_adjustment: false,
  value_change: false,
  money_put_in: false,
  starting_balance: false,
  opening_balance: false,
  created_at: "2026-11-12T12:00:00Z",
  ...over,
});

type Query = Record<string, unknown>;
const queryOf = (init: CallInit) => (init.params?.query ?? {}) as Query;

/** Rows named for the order asked for, in an order no client sort gives:
 * what is on screen can only be the server's. */
const answered = (query: Query): Reply => {
  const { offset = 0, limit, sort = "date" } = query;
  const items = limit === 1 ? [] : [3, 1, 2].map((n) => row(n + Number(offset), { payee: `${String(sort)} ${n + Number(offset)}` }));
  return ok({ items, total: 120, has_more: true, limit, offset });
};

function routes(list: (query: Query) => Reply | Promise<Reply> = answered) {
  const checking = accountOut({ id: "a-1", name: "Everyday Checking", path: "assets.checking" });
  mockApi({
    "GET /accounts": ok([checking]),
    "GET /accounts/{account_id}": ok(checking),
    "GET /accounts/{account_id}/charts/balance": balanceChartRoute,
    "GET /categories": ok([]),
    "GET /matching/proposed": ok([]),
    "GET /transactions": (init) => queryOf(init).register_section === "ahead" ? ok({ items: [] }) : list(queryOf(init)),
    "POST /transactions/selection/totals": ok({ count: 1, totals: [{ currency: "USD", total: "-418.2000" }], without_amount: 0 }),
  });
}

function Address() {
  const { pathname, search } = useLocation();
  const navigate = useNavigate();
  return (
    <>
      <output data-testid="address">{pathname + search}</output>
      <button onClick={() => navigate("/elsewhere")}>Leave</button>
      <button onClick={() => navigate(-1)}>Back</button>
    </>
  );
}

const PAGES = [
  ["an account's register", "/accounts/a-1"],
  ["Transactions", "/transactions"],
] as const;

const open = (route: string) =>
  renderWithProviders(
    <>
      <Routes>
        <Route path="/accounts/:accountId" element={<AccountRegister />} />
        <Route path="/transactions" element={<Transactions />} />
        <Route path="/elsewhere" element={<p>Elsewhere</p>} />
      </Routes>
      <Address />
    </>,
    { route },
  );

const address = () => new URLSearchParams(screen.getByTestId("address").textContent!.split("?")[1]);
/** What the list was last asked for, not a count (limit 1). */
const asked = () =>
  apiMock.GET.mock.calls
    .filter(([path, init]) => path === "/transactions" && queryOf(init as CallInit).limit !== 1 && queryOf(init as CallInit).register_section !== "ahead")
    .map(([, init]) => queryOf(init as CallInit))
    .at(-1)!;
const order = () => [asked().sort, asked().direction];
const header = (name: string) => screen.getByRole("columnheader", { name });
const button = (name: string) => within(header(name)).getByRole("button", { name });
const payees = () => screen.getAllByText(/^(date|payee|category|amount|cleared) \d+$/).map((el) => el.textContent);

describe.each(PAGES)("Sorting %s by a column (#1589)", (_, route) => {
  it("opens newest first and asks for no order", async () => {
    routes();
    open(route);
    await screen.findByText("date 1");
    expect(order()).toEqual([undefined, undefined]);
    expect(header("Date")).toHaveAttribute("aria-sort", "descending");
    for (const name of ["Payee", "Category", "Amount"]) {
      expect(header(name)).not.toHaveAttribute("aria-sort");
      expect(button(name).querySelector("svg")).toBeNull();
    }
    expect(button("Date").querySelector("svg")).not.toBeNull();
  });

  it.each([
    ["Payee", "payee", "asc", "desc"],
    ["Category", "category", "asc", "desc"],
    ["Amount", "amount", "desc", "asc"],
  ])("%s sorts the way it reads first, then the other way", async (name, sort, first, second) => {
    routes();
    const { user } = open(route);
    await screen.findByText("date 1");
    const says = { asc: "ascending", desc: "descending" } as Record<string, string>;
    for (const direction of [first, second, first]) {
      await user.click(button(name));
      await waitFor(() => expect(order()).toEqual([sort, direction]));
      expect(header(name)).toHaveAttribute("aria-sort", says[direction]);
      expect(header("Date")).not.toHaveAttribute("aria-sort");
      expect([address().get("sort"), address().get("direction")]).toEqual([sort, direction]);
    }
    // The server's order, as it came.
    await waitFor(() => expect(payees()).toEqual([`${sort} 3`, `${sort} 1`, `${sort} 2`]));
  });

  it("Date returns to the usual order, and a second click lists the oldest first", async () => {
    routes();
    const { user } = open(route);
    await screen.findByText("date 1");
    await user.click(button("Payee"));
    await screen.findByText("payee 1");
    await user.click(button("Date"));
    await waitFor(() => expect(order()).toEqual([undefined, undefined]));
    expect(address().get("sort")).toBeNull();
    expect(address().get("direction")).toBeNull();
    await user.click(button("Date"));
    await waitFor(() => expect(order()).toEqual(["date", "asc"]));
    expect(header("Date")).toHaveAttribute("aria-sort", "ascending");
  });

  it("starts at the first page, then pages by offset in the same order", async () => {
    routes();
    const { user } = open(route);
    await screen.findByText("date 1");
    await user.click(screen.getByRole("button", { name: "Next" }));
    await screen.findByText("date 51");
    await user.click(button("Amount"));
    await screen.findByText("amount 1");
    expect(asked()).toMatchObject({ sort: "amount", direction: "desc", offset: 0 });
    await user.click(screen.getByRole("button", { name: "Next" }));
    await screen.findByText("amount 51");
    expect(asked()).toMatchObject({ sort: "amount", direction: "desc", offset: 50, limit: 50 });
    expect(asked()).not.toHaveProperty("after");
  });

  it("is kept in the address, so a reload and Back keep it", async () => {
    routes();
    const { user } = open(`${route}?sort=payee&direction=desc`);
    await screen.findByText("payee 1");
    expect(order()).toEqual(["payee", "desc"]);
    expect(header("Payee")).toHaveAttribute("aria-sort", "descending");
    await user.click(button("Amount"));
    await screen.findByText("amount 1");
    await user.click(screen.getByRole("button", { name: "Leave" }));
    await screen.findByText("Elsewhere");
    await user.click(screen.getByRole("button", { name: "Back" }));
    await screen.findByText("amount 1");
    expect(order()).toEqual(["amount", "desc"]);
  });

  it("an order the address misspells is the usual one", async () => {
    routes();
    open(`${route}?sort=colour&direction=sideways`);
    await screen.findByText("date 1");
    expect(order()).toEqual([undefined, undefined]);
  });

  it("keeps the selection and its total", async () => {
    routes();
    const { user } = open(route);
    await screen.findByText("date 1");
    await user.click(screen.getByRole("button", { name: "Select" }));
    await user.click(screen.getByRole("checkbox", { name: /^Select date 1,/ }));
    const line = () => document.querySelector('[aria-label="Selection"] [aria-live]');
    await waitFor(() => expect(line()).toHaveTextContent("1 selected · -$418.20"));
    await user.click(button("Payee"));
    expect(line()).toHaveTextContent("1 selected · -$418.20");
    await screen.findByText("payee 1");
    expect(line()).toHaveTextContent("1 selected · -$418.20");
    expect(screen.getByRole("checkbox", { name: /^Select payee 1,/ })).toBeChecked();
    expect(apiMock.POST).toHaveBeenCalledTimes(1);
  });

  it("keeps the rows and the focus while the next order loads", async () => {
    let release = () => {};
    const held = new Promise<void>((resolve) => { release = resolve; });
    routes(async (query) => {
      if (query.sort === "payee") await held;
      return answered(query);
    });
    const { user } = open(route);
    await screen.findByText("date 1");
    await user.click(button("Payee"));
    expect(screen.getByText("date 1")).toBeInTheDocument();
    expect(header("Payee")).toHaveAttribute("aria-sort", "ascending");
    expect(screen.getByRole("table")).toHaveAttribute("aria-busy", "true");
    release();
    await screen.findByText("payee 1");
    expect(screen.getByRole("table")).not.toHaveAttribute("aria-busy");
    expect(button("Payee")).toHaveFocus();
  });
});

describe("The Balance column under a sort (#1589)", () => {
  const balances = () => screen.queryAllByText("$6,654.00");

  it("shows a figure in date order only", async () => {
    routes();
    const { user } = open("/accounts/a-1");
    await screen.findByText("date 1");
    expect(balances()).toHaveLength(3);
    await user.click(button("Payee"));
    expect(balances()).toHaveLength(0);
    await screen.findByText("payee 1");
    expect(screen.getByRole("columnheader", { name: "Balance" })).toBeInTheDocument();
    expect(balances()).toHaveLength(0);
    await user.click(button("Date"));
    await user.click(button("Date"));
    await waitFor(() => expect(order()).toEqual(["date", "asc"]));
    await waitFor(() => expect(balances()).toHaveLength(3));
  });

  it("shows none while the rows on screen are still those of another order", async () => {
    let release = () => {};
    const held = new Promise<void>((resolve) => { release = resolve; });
    routes(async (query) => {
      if (query.sort === undefined && query.limit !== 1) await held;
      return answered(query);
    });
    const { user } = open("/accounts/a-1?sort=payee&direction=asc");
    await screen.findByText("payee 1");
    await user.click(button("Date"));
    expect(header("Date")).toHaveAttribute("aria-sort", "descending");
    expect(screen.getByText("payee 1")).toBeInTheDocument();
    expect(balances()).toHaveLength(0);
    release();
    await screen.findByText("date 1");
    expect(balances()).toHaveLength(3);
  });
});

describe("The Cleared header (#1589)", () => {
  it("lists what is not cleared first", async () => {
    routes();
    const { user } = open("/transactions");
    await screen.findByText("date 1");
    await user.click(button("Cleared"));
    await waitFor(() => expect(order()).toEqual(["cleared", "asc"]));
    expect(header("Cleared")).toHaveAttribute("aria-sort", "ascending");
    await user.click(button("Cleared"));
    await waitFor(() => expect(order()).toEqual(["cleared", "desc"]));
  });

  it("leaves Balance and Actions as plain headers", () => {
    routes();
    renderWithProviders(
      <RegisterTable accountPath="assets.checking" items={[row(1)]}
        sorting={{ order: { sort: "date", direction: "desc" }, by: () => {}, loading: false }} />,
    );
    for (const name of ["Balance", "Actions"]) expect(within(header(name)).queryByRole("button")).toBeNull();
  });
});
