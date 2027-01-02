import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { Route, Routes } from "react-router-dom";
import { describe, expect, it } from "vitest";
import type { components } from "../../api/schema";
import AccountRegister from "../../pages/AccountRegister";
import Transactions from "../../pages/Transactions";
import { apiMock, fail, mockApi, ok, type CallInit, type Reply } from "../../test/api";
import { accountOut, balanceChartRoute, tagOut } from "../../test/fixtures";
import { renderWithProviders } from "../../test/render";
import { focusTip, hoverTip } from "../../test/tooltip";

type TransactionOut = components["schemas"]["TransactionOut"];

const row = (n: number, over: Partial<TransactionOut> = {}): TransactionOut => ({
  id: `tx-${n}`,
  date: "2026-11-12",
  payee: `Shop ${n}`,
  description: null,
  status: "posted",
  origin: "import",
  amount: "-1.0000",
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

const TOTALS = "/transactions/selection/totals";
const VIEW = 1284;
const usd = (total: string) => [{ currency: "USD", total }];

/** A made-up total no sum of the rows gives, so a figure on screen can only
 * be the server's. */
const answered = (init: CallInit): Reply => {
  const body = init.body as { transaction_ids?: string[]; excluded_ids?: string[] };
  const count = body.transaction_ids ? body.transaction_ids.length : VIEW - (body.excluded_ids?.length ?? 0);
  return ok({ count, totals: usd(body.transaction_ids ? "-418.2000" : "-52300.1000"), without_amount: 0 });
};

function routes(totals: (init: CallInit) => Reply | Promise<Reply> = answered) {
  const checking = accountOut({ id: "a-1", name: "Everyday Checking", path: "assets.checking" });
  mockApi({
    "GET /accounts": ok([checking]),
    "GET /accounts/{account_id}": ok(checking),
    "GET /accounts/{account_id}/charts/balance": balanceChartRoute,
    "GET /categories": ok([]),
    "GET /matching/proposed": ok([]),
    "GET /transactions": (init) => {
      const { offset = 0, limit, register_section } = init.params?.query ?? {};
      const items = limit === 1 || register_section === "ahead" ? [] : [1, 2, 3, 4].map((n) => row(n + Number(offset)));
      return ok({ items, total: VIEW, has_more: true, limit, offset });
    },
    [`POST ${TOTALS}`]: totals,
  });
}

const transactions = (route = "/transactions") => renderWithProviders(<Transactions />, { route });
const register = (route = "/accounts/a-1") =>
  renderWithProviders(
    <Routes>
      <Route path="/accounts/:accountId" element={<AccountRegister />} />
    </Routes>,
    { route },
  );

const asked = () =>
  apiMock.POST.mock.calls
    .filter(([path]) => path === TOTALS)
    .map(([, init]) => ({ query: (init as CallInit).params?.query, body: (init as CallInit).body }));
const box = (n: number) => screen.getByRole("checkbox", { name: new RegExp(`^Select Shop ${n},`) });
const line = () => within(screen.getByRole("group", { name: "Selection" }));
const reads = async (text: string) =>
  waitFor(() => expect(document.querySelector('[aria-label="Selection"] [aria-live]')).toHaveTextContent(text));
const select = async (user: ReturnType<typeof transactions>["user"]) => {
  await screen.findByText("Shop 1");
  await user.click(screen.getByRole("button", { name: "Select" }));
};

describe("Selecting transactions (#1590)", () => {
  it("shows no checkbox until Select is pressed, and Done puts the page back", async () => {
    routes();
    const { user } = transactions();
    await screen.findByText("Shop 1");
    expect(screen.queryByRole("checkbox")).toBeNull();

    await user.click(screen.getByRole("button", { name: "Select" }));
    // The line is directly above the table; the list's count stays.
    const shown = screen.getByRole("group", { name: "Selection" });
    expect(shown.compareDocumentPosition(screen.getByRole("table"))).toBe(Node.DOCUMENT_POSITION_FOLLOWING);
    expect(shown).toHaveClass("sticky");
    expect(screen.getByText(`Showing 1 to 4 of ${VIEW} transactions`)).toBeInTheDocument();
    expect(screen.getAllByRole("columnheader")[0]).toContainElement(
      screen.getByRole("checkbox", { name: "Select every row on this page" }),
    );
    await reads("Select transactions to add them up.");
    await user.click(box(1));
    await reads("1 selected · -$418.20");

    await user.click(line().getByRole("button", { name: "Done" }));
    expect(screen.queryByRole("checkbox")).toBeNull();
    expect(screen.getByText(`Showing 1 to 4 of ${VIEW} transactions`)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Select" })).toHaveFocus();
    // The selection is forgotten.
    await user.click(screen.getByRole("button", { name: "Select" }));
    expect(box(1)).not.toBeChecked();
  });

  it("asks once ticking pauses, by id, and never adds anything itself", async () => {
    routes();
    const { user } = transactions();
    await select(user);
    expect(asked()).toEqual([]);
    for (const n of [1, 2, 3]) fireEvent.click(box(n));
    await reads("3 selected · -$418.20");
    expect(asked()).toEqual([{ query: {}, body: { transaction_ids: ["tx-1", "tx-2", "tx-3"] } }]);
  });

  it("asks from the chosen account's side", async () => {
    routes();
    const { user } = transactions("/transactions?account=a-1");
    await select(user);
    await user.click(box(2));
    await reads("1 selected");
    expect(asked()).toEqual([{ query: { account: "a-1" }, body: { transaction_ids: ["tx-2"] } }]);
  });

  it("Select All sends the view's filters, then the rows taken out, and Clear empties it", async () => {
    routes();
    const { user } = transactions("/transactions?q=shop&category=expenses.dining");
    await select(user);
    await user.click(line().getByRole("button", { name: "Select All 1,284" }));
    await reads("All 1,284 selected · -$52,300.10");
    const query = { q: "shop", category: "expenses.dining", status: ["pending", "posted", "unmatched"] };
    expect(asked()).toEqual([{ query, body: { excluded_ids: [] } }]);
    expect(box(4)).toBeChecked();

    await user.click(box(4));
    await reads("1,283 selected");
    expect(asked().at(-1)).toEqual({ query, body: { excluded_ids: ["tx-4"] } });
    await user.click(line().getByRole("button", { name: "Select All 1,284" }));
    await reads("All 1,284 selected");

    await user.click(line().getByRole("button", { name: "Clear" }));
    await reads("Select transactions to add them up.");
    expect(box(1)).not.toBeChecked();
  });

  it("keeps the selection on the next page, and a change of filters clears it", async () => {
    routes();
    const { user } = transactions();
    await select(user);
    await user.click(box(1));
    await user.click(screen.getByRole("button", { name: "Next" }));
    await screen.findByText("Shop 51");
    await user.click(box(51));
    await reads("2 selected");
    await user.click(screen.getByRole("button", { name: "Previous" }));
    await screen.findByText("Shop 1");
    expect(box(1)).toBeChecked();

    await user.selectOptions(screen.getByLabelText("Transaction status"), "Posted only");
    await reads("Select transactions to add them up.");
    await screen.findByText("Shop 1");
    expect(box(1)).not.toBeChecked();
  });

  it("never asks for every row of the new filters when they change after Select All", async () => {
    routes();
    const { user } = transactions();
    await select(user);
    await user.click(line().getByRole("button", { name: /Select All/ }));
    await reads("All 1,284 selected");
    await user.selectOptions(screen.getByLabelText("Transaction status"), "Posted only");
    await screen.findByText("Shop 1");
    await new Promise((resolve) => setTimeout(resolve, 300));
    expect(asked()).toHaveLength(1);
  });

  it("shows no total from before the selection was cleared", async () => {
    let release = () => {};
    let held: Promise<void> | undefined;
    routes(async (init) => {
      await held;
      return answered(init);
    });
    const { user } = transactions();
    await select(user);
    await user.click(line().getByRole("button", { name: /Select All/ }));
    await reads("All 1,284 selected");
    held = new Promise((resolve) => (release = resolve));
    await user.click(line().getByRole("button", { name: "Clear" }));
    await user.click(box(1));
    await waitFor(() => expect(asked()).toHaveLength(2));
    // Said on screen only, until the answer is there to announce.
    expect(line().getByText("Adding up…")).toHaveAttribute("aria-hidden", "true");
    expect(document.querySelector('[aria-label="Selection"] [aria-live]')).toBeEmptyDOMElement();
    release();
    await reads("1 selected · -$418.20");
    expect(line().queryByText("Adding up…")).toBeNull();
  });

  it("names a transfer by its other account", async () => {
    routes();
    mockApi({
      "GET /transactions": ok({
        items: [row(1), row(2, { is_transfer: true, payee: null, transfer_account_path: "assets.savings", amount: "250.0000" })],
        total: 2, limit: 50, offset: 0,
      }),
    });
    const { user } = transactions();
    await select(user);
    expect(screen.getByRole("checkbox", { name: /^Select Transfer to .*, Nov 12, 2026, -\$250\.00$/ })).toBeInTheDocument();
  });

  it("the header's checkbox takes the rows of the page, and says when only some are ticked", async () => {
    routes();
    const { user } = transactions();
    await select(user);
    const header = screen.getByRole<HTMLInputElement>("checkbox", { name: "Select every row on this page" });
    await user.click(box(2));
    expect(header.indeterminate).toBe(true);
    await user.click(header);
    await reads("4 selected");
    expect(header).toBeChecked();
    await user.click(header);
    await reads("Select transactions to add them up.");
  });

  it("Shift-click ticks from the last row ticked, and Space ticks the row in focus", async () => {
    routes();
    const { user } = transactions();
    await select(user);
    await user.click(box(4));
    await user.keyboard("{Shift>}");
    await user.click(box(2));
    await user.keyboard("{/Shift}");
    await reads("3 selected");
    expect(box(1)).not.toBeChecked();
    expect(box(3)).toBeChecked();

    box(1).focus();
    await user.keyboard(" ");
    await reads("4 selected");
  });

  it("Escape leaves select mode, but not while typing in a field", async () => {
    routes();
    const { user } = transactions();
    await select(user);
    await user.click(screen.getByLabelText("Search transactions"));
    await user.keyboard("{Escape}");
    expect(box(1)).toBeInTheDocument();
    await user.click(box(1));
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("checkbox")).toBeNull();
    expect(screen.getByRole("button", { name: "Select" })).toHaveFocus();
  });

  it("shows each currency's total, and how many rows were not added and why", async () => {
    routes(() =>
      ok({
        count: 12,
        totals: [{ currency: "EUR", total: "35.0000" }, { currency: "USD", total: "-418.2000" }],
        without_amount: 2,
      }),
    );
    const { user } = transactions();
    await select(user);
    await user.click(box(1));
    await reads("12 selected · €35.00 · -$418.20 · 2 not added");
    const why = "Void transactions and ones with no amount are not added.";
    const words = line().getByText("2 not added");
    expect(await hoverTip(words)).toHaveTextContent(why);
    expect(await focusTip(words)).toHaveTextContent(why);
  });

  it("changes the announced line once per answer, never to a count without its total", async () => {
    routes();
    const { user } = transactions();
    await select(user);
    const live = document.querySelector('[aria-label="Selection"] [aria-live="polite"]')!;
    const heard: string[] = [];
    const watch = new MutationObserver(() => heard.push(live.textContent ?? ""));
    watch.observe(live, { childList: true, characterData: true, subtree: true });
    await user.click(box(1));
    await reads("1 selected");
    await user.click(box(2));
    await reads("2 selected");
    watch.disconnect();
    expect(heard.filter(Boolean)).toEqual(["1 selected · -$418.20", "2 selected · -$418.20"]);
  });

  it("asks again when the ledger changes, and keeps the selection", async () => {
    let total = "-418.2000";
    routes(() => ok({ count: 1, totals: usd(total), without_amount: 0 }));
    const { user, queryClient } = transactions();
    await select(user);
    await user.click(box(1));
    await reads("1 selected · -$418.20");
    total = "-500.0000";
    await queryClient.invalidateQueries();
    await reads("1 selected · -$500.00");
    expect(box(1)).toBeChecked();
  });

  it("says when the total could not be read, and asks again", async () => {
    let broken = true;
    routes((init) => (broken ? fail(503, "busy") : answered(init)));
    const { user } = transactions();
    await select(user);
    await user.click(box(1));
    expect(await screen.findByText("Could not add up the selection: busy")).toBeInTheDocument();
    broken = false;
    await user.click(screen.getByRole("button", { name: "Try again" }));
    await reads("1 selected · -$418.20");
  });

  it("selects in every view of an account's register, from its side", async () => {
    routes();
    const { user } = register();
    for (const [tab, filters] of [
      ["All activity", { register_view: "activity", forecast_days: 30 }],
      ["Not cleared", { status: ["unmatched"] }],
      ["Upcoming", { status: ["upcoming"] }],
    ] as const) {
      await user.click(screen.getByRole("tab", { name: new RegExp(tab) }));
      await screen.findByText("Shop 1");
      if (screen.queryAllByRole("checkbox").length === 0) await user.click(screen.getByRole("button", { name: "Select" }));
      await user.click(await line().findByRole("button", { name: tab === "All activity" ? "Select All" : "Select All 1,284" }));
      await reads("All 1,284 selected · -$52,300.10");
      expect(asked().at(-1)).toEqual({ query: { account: "a-1", ...filters }, body: { excluded_ids: [] } });
    }
    await user.click(line().getByRole("button", { name: "Clear" }));
    await user.click(box(3));
    await reads("1 selected");
    expect(asked().at(-1)).toEqual({ query: { account: "a-1" }, body: { transaction_ids: ["tx-3"] } });
  });

  it("gives a linked transaction from outside the page no checkbox", async () => {
    routes();
    mockApi({
      "GET /transactions/{tx_id}": ok({
        ...row(99),
        postings: [{ id: "p-1", account_id: "a-1", account_path: "assets.checking", amount: "-1.0000", currency: "USD" }],
      }),
    });
    const { user } = register("/accounts/a-1?transaction=tx-99");
    await screen.findByText("Shop 99");
    await user.click(screen.getByRole("button", { name: "Select" }));
    expect(screen.queryByRole("checkbox", { name: /Shop 99/ })).toBeNull();
    await user.click(screen.getByRole("checkbox", { name: "Select every row on this page" }));
    await reads("4 selected");
  });
});

describe("Tag… on a selection (#1728)", () => {
  const STATE = "/transactions/selection/tags/state";
  const APPLY = "/transactions/selection/tags";
  const [MAINE, WORK, GIFT] = ["Maine 2026", "Work expense", "Gift"].map((name) => tagOut(name));
  const share = ({ id, name, color }: typeof MAINE, count: number) => ({ id, name, color, count });
  const sent = (path: string) => apiMock.POST.mock.calls.filter(([p]) => p === path).map(([, init]) => init);

  /** Three rows ticked: all have Maine 2026, one has Work expense. */
  async function openPicker(more: ReturnType<typeof share>[] = []) {
    const count = 3;
    routes();
    mockApi({
      "GET /tags": ok([GIFT, MAINE, WORK]),
      [`POST ${STATE}`]: ok({ count, tags: [share(MAINE, count), share(WORK, 1), ...more] }),
      [`POST ${APPLY}`]: ok({ count, tags: [], changed: 2 }),
    });
    const { user } = register();
    await select(user);
    for (const n of [1, 2, 3]) await user.click(box(n));
    await user.click(line().getByRole("button", { name: "Tag…" }));
    const picker = within(await screen.findByRole("dialog", { name: "Tag the selected transactions" }));
    await picker.findByRole("checkbox", { name: /Maine 2026/ });
    return { user, picker, tick: (name: string) => picker.getByRole("checkbox", { name: new RegExp(name) }) };
  }

  it("says how many have each tag, those with one first, and asks with the rows' ids", async () => {
    const { picker, tick } = await openPicker();
    expect(picker.getAllByRole("listitem").map((li) => li.textContent)).toEqual([
      "Maine 2026all 3", "Work expense1 of 3", "Gift",
    ]);
    expect(tick("Maine 2026")).toBeChecked();
    expect(tick("Work expense")).toBePartiallyChecked();
    expect(tick("Gift")).not.toBeChecked();
    expect(picker.getByRole("button", { name: "Apply" })).toBeDisabled();
    expect(sent(STATE)).toEqual([
      { params: { query: { account: "a-1" } }, body: { transaction_ids: ["tx-1", "tx-2", "tx-3"] } },
    ]);
  });

  it("changes only what was clicked, and a mixed tag clicked round is left alone", async () => {
    const { user, picker, tick } = await openPicker();
    await user.click(tick("Gift"));
    await user.click(tick("Maine 2026"));
    await user.click(tick("Work expense"));
    expect(tick("Work expense")).toBeChecked();
    await user.click(tick("Work expense"));
    expect(tick("Work expense")).not.toBeChecked();
    await user.click(tick("Work expense"));
    expect(tick("Work expense")).toBePartiallyChecked();
    await user.click(picker.getByRole("button", { name: "Apply" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(sent(APPLY)).toEqual([
      {
        params: { query: { account: "a-1" } },
        body: { transaction_ids: ["tx-1", "tx-2", "tx-3"], add: [GIFT.id], remove: [MAINE.id] },
      },
    ]);
    expect(screen.getByText("2 transactions changed")).toBeInTheDocument();
    // The selection stays, for another tag or the total.
    expect(box(1)).toBeChecked();
  });

  it("shows a tag that is only on split lines as one that some have", async () => {
    const { picker, tick } = await openPicker([share(GIFT, 0)]);
    expect(tick("Gift")).toBePartiallyChecked();
    expect(picker.getByText("on split lines")).toBeInTheDocument();
  });

  it("creates a tag from the name typed, ticked, and applies it only on Apply", async () => {
    const { user, picker, tick } = await openPicker();
    const made = tagOut("Camping");
    mockApi({ "POST /tags": ok(made), "GET /tags": ok([GIFT, MAINE, WORK, made]) });
    await user.type(picker.getByRole("textbox", { name: "Find or create a tag" }), "Camping{Enter}");
    await waitFor(() => expect(tick("Camping")).toBeChecked());
    expect(sent(APPLY)).toEqual([]);
    await user.click(picker.getByRole("button", { name: "Apply" }));
    await waitFor(() => expect(sent(APPLY)).toHaveLength(1));
    expect(sent(APPLY)[0]).toMatchObject({ body: { add: [made.id], remove: [] } });
  });

  it("tags all of a filtered list by its filters, and says a refusal in the picker", async () => {
    routes();
    mockApi({
      "GET /tags": ok([MAINE]),
      [`POST ${STATE}`]: ok({ count: VIEW, tags: [] }),
      [`POST ${APPLY}`]: fail(422, "Nothing was changed."),
    });
    const { user } = transactions("/transactions?q=shop");
    await select(user);
    await user.click(box(1));
    await user.click(line().getByRole("button", { name: /^Select All/ }));
    await user.click(box(2));
    await user.click(line().getByRole("button", { name: "Tag…" }));
    await user.click(await screen.findByRole("checkbox", { name: "Maine 2026" }));
    await user.click(screen.getByRole("button", { name: "Apply" }));
    expect(await screen.findByText("Nothing was changed.")).toBeInTheDocument();
    expect(sent(APPLY)[0]).toMatchObject({
      params: { query: { q: "shop" } },
      body: { excluded_ids: ["tx-2"], add: [MAINE.id], remove: [] },
    });
  });
});
