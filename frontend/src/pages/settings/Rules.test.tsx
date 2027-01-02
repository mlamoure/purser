import { screen, waitFor, within } from "@testing-library/react";
import { Route, Routes } from "react-router-dom";
import { describe, expect, it } from "vitest";
import { apiMock, fail, mockApi, ok } from "../../test/api";
import { accountOut, brief, tagOut } from "../../test/fixtures";
import { renderWithProviders } from "../../test/render";
import { rowAction, rowMenuItems } from "../../test/rowMenu";
import Rules, { RulesTabs } from "./Rules";

/** Settings, Rules as the app routes it (#1488): a tab per kind. */
const renderRules = (route = "/settings/rules") =>
  renderWithProviders(
    <Routes>
      <Route path="/settings/rules" element={<RulesTabs />}>
        <Route index element={<Rules kind="categorize" />} />
        <Route path="rename" element={<Rules kind="rename" />} />
        <Route path="transfers" element={<Rules kind="transfer_link" />} />
      </Route>
    </Routes>,
    { route },
  );

const rule = (over: Record<string, unknown>) => ({
  id: "r-1",
  type: "categorize",
  state: "active",
  priority: 100,
  predicate: 'account in assets.checking AND payee contains "acme"',
  action: "-> expenses.fitness",
  applied_count: 4,
  note: null,
  window_days: null,
  payee_scope: null,
  ...over,
});

const transferRule = (over: Record<string, unknown> = {}) =>
  rule({
    id: "r-2",
    type: "transfer_link",
    predicate: 'a leg\'s payee starts with "example gym" AND legs <= 5 days apart',
    action: "link assets.checking <-> assets.savings",
    window_days: 5,
    applied_count: 3,
    last_applied_at: "2026-11-30T09:00:00Z",
    sentence:
      'Link transfers between Checking and Savings when a side\'s payee starts with "example gym", of any amount, up to 5 days apart, from 2026-10-01',
    pair_account_a: "a-1",
    pair_account_b: "a-2",
    payee_prefix: "example gym",
    payee_scope_id: null,
    amount_exact: null,
    effective_from: "2026-10-01",
    own_window_days: null,
    ...over,
  });

const ACCOUNTS = [
  accountOut({ id: "a-1", name: "Checking", path: "assets.checking" }),
  accountOut({ id: "a-2", name: "Savings", path: "assets.savings", type: "savings" }),
];

describe("Settings, Rules: grouped, transfer rules as sentences (decision 241)", () => {
  it("opens on Categorize, a tab per kind with its live rules, a categorize rule in words", async () => {
    mockApi({
      "GET /rules": ok([
        rule({}),
        rule({ id: "r-3", predicate: 'description contains "CLEANING SVC"', action: "-> expenses.fitness" }),
        rule({ id: "r-4", state: "archived", predicate: 'payee contains "old gym"' }),
        rule({ id: "r-5", type: "rename", predicate: 'payee prefix "AMZN"', action: '-> payee "Amazon"', payee_name: "Amazon" }),
        transferRule(),
      ]),
      "GET /categories": ok([
        accountOut({ id: "c-1", name: "Fitness", path: "expenses.fitness", type: "category_expense", is_virtual: true }),
      ]),
      "GET /accounts": ok(ACCOUNTS),
    });
    const { user } = renderRules();

    // The tabs (#1488, D6): links, the open one marked as the page, each
    // with its kind's live rules (a deleted one does not count).
    const tabs = await screen.findByRole("navigation", { name: "Rules" });
    await waitFor(() =>
      expect(within(tabs).getAllByRole("link").map((l) => l.textContent)).toEqual([
        "Categorize 2",
        "Rename & tag 1",
        "Transfers 1",
      ]),
    );
    expect(within(tabs).getByRole("link", { name: "Categorize 2" })).toHaveAttribute("aria-current", "page");
    expect(within(tabs).getByRole("link", { name: "Transfers 1" })).toHaveAttribute("href", "/settings/rules/transfers");
    // Categorize's card alone, unchanged.
    expect(screen.getByRole("heading", { name: "Categorize" })).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Transfers" })).not.toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Rename & tag" })).not.toBeInTheDocument();
    const row = (await screen.findByText('On Checking, payee contains "acme"')).closest("tr")!;
    expect(await within(row).findByText("Category Fitness")).toBeInTheDocument();
    const stored = within(row).getByText("As stored").closest("details")!;
    expect(stored).toHaveTextContent('account in assets.checking AND payee contains "acme" -> expenses.fitness');
    // A rule on the description says bank text (#1488).
    expect(screen.getByText('Bank text contains "CLEANING SVC"')).toBeInTheDocument();

    // Each tab is its kind's card; keyboard reaches the tabs in order.
    await user.click(within(tabs).getByRole("link", { name: "Transfers 1" }));
    expect(await screen.findByRole("heading", { name: "Transfers" })).toBeInTheDocument();
    const item = screen.getByRole("listitem", { name: /Link transfers between Checking and Savings/ });
    expect(within(item).getByText("Linked 3 times · last on Nov 30, 2026")).toBeInTheDocument();
    expect(within(item).getByText("Active")).toBeInTheDocument();
    // Its actions in its ⋯ menu (#1498).
    expect(await rowMenuItems(user, item)).toEqual(["Edit…", "Pause", "Show its links", "Delete…"]);
    expect(screen.queryByRole("heading", { name: "Categorize" })).not.toBeInTheDocument();
    expect(within(tabs).getByRole("link", { name: "Transfers 1" })).toHaveAttribute("aria-current", "page");
    await user.click(within(tabs).getByRole("link", { name: "Rename & tag 1" }));
    expect(await screen.findByRole("heading", { name: "Rename & tag" })).toBeInTheDocument();
    expect(screen.queryByText("transfer_link")).not.toBeInTheDocument();
  });

  it("says what a rename rule does: a name, tags, or both (#1728)", async () => {
    const [lake, work] = [brief(tagOut("Lake house")), brief(tagOut("Work expense", { color: "amber" }))];
    const rename = (id: string, over: Record<string, unknown>) =>
      rule({ id, type: "rename", predicate: `payee contains "${id}"`, ...over });
    mockApi({
      "GET /rules": ok([
        rename("blue", { action: '-> payee "Blue Bottle"', payee_name: "Blue Bottle", tags: [] }),
        rename("inn", { action: '-> payee "Harbor Inn", tags "Work expense"', payee_name: "Harbor Inn", tags: [work] }),
        rename("power", { action: '-> tags "Lake house", "Work expense"', payee_name: null, tags: [lake, work] }),
        rename("old", { action: "-> a deleted tag", payee_name: null, tags: [], state: "archived" }),
      ]),
      "GET /categories": ok([]),
      "GET /accounts": ok(ACCOUNTS),
    });
    renderRules("/settings/rules/rename");
    expect(await screen.findByText(/every rule that matches adds its tags\.$/)).toBeInTheDocument();
    const then = (id: string) =>
      within(screen.getByText(`Payee contains "${id}"`).closest("tr")!).getAllByRole("cell")[2].textContent;
    expect(then("blue")).toMatch(/^Rename the payee to "Blue Bottle"As stored/);
    expect(then("inn")).toMatch(/^Rename the payee to "Harbor Inn"Add the tagWork expenseAs stored/);
    expect(then("power")).toMatch(/^Add the tagsLake houseWork expenseAs stored-?/);
    expect(then("old")).toMatch(/^Add a deleted tagAs stored/);
  });

  it("keeps a draft's Activate visible and puts the rest of a rule's actions in its ⋯ menu (#1498)", async () => {
    mockApi({
      "GET /rules": ok([
        rule({}),
        rule({ id: "r-6", state: "draft", predicate: 'payee contains "corner cafe"' }),
        rule({ id: "r-7", state: "disabled", predicate: 'payee contains "old gym"' }),
      ]),
      "GET /categories": ok([]),
      "GET /accounts": ok(ACCOUNTS),
    });
    const { user } = renderRules();
    const row = (text: string) => screen.getByText(text).closest("tr")!;
    await screen.findByText('On Checking, payee contains "acme"');
    expect(within(row('On Checking, payee contains "acme"')).queryByRole("button", { name: "Pause" })).toBeNull();
    expect(await rowMenuItems(user, row('On Checking, payee contains "acme"'))).toEqual(["Pause", "Delete…"]);
    const draft = row('Payee contains "corner cafe"');
    expect(within(draft).getByRole("button", { name: "Activate" })).toBeInTheDocument();
    expect(await rowMenuItems(user, draft)).toEqual(["Delete…"]);
    expect(await rowMenuItems(user, row('Payee contains "old gym"'))).toEqual(["Resume", "Delete…"]);
  });

  it("opens a linked rule's own tab, keeping the address's rule", async () => {
    mockApi({
      "GET /rules": ok([rule({}), transferRule()]),
      "GET /categories": ok([]),
      "GET /accounts": ok(ACCOUNTS),
    });
    renderRules("/settings/rules?rule=r-2");
    expect(await screen.findByRole("form", { name: "Edit transfer rule" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Transfers 1" })).toHaveAttribute("aria-current", "page");
  });

  it("edits an active transfer rule, confirming the count a change would link", async () => {
    let calls = 0;
    mockApi({
      "GET /rules": ok([transferRule()]),
      "GET /categories": ok([]),
      "GET /accounts": ok(ACCOUNTS),
      "PATCH /rules/{rule_id}": () =>
        ++calls === 1
          ? fail(422, "this change would link 2 more pair(s) now; re-send with confirm_links=2 to proceed")
          : ok(transferRule({ own_window_days: 9 })),
    });
    const { user } = renderRules("/settings/rules?rule=r-2");

    const form = await screen.findByRole("form", { name: "Edit transfer rule" });
    expect(within(form).getByLabelText("Payee starts with")).toHaveValue("example gym");
    await user.type(within(form).getByLabelText("Days apart"), "9");
    await user.click(within(form).getByRole("button", { name: "Save" }));
    expect(await within(form).findByText(/This change links 2 more pairs now/)).toBeInTheDocument();
    await user.click(within(form).getByRole("button", { name: "Link 2 pairs and save" }));
    await waitFor(() => expect(calls).toBe(2));
    expect(apiMock.PATCH).toHaveBeenLastCalledWith("/rules/{rule_id}", {
      params: { path: { rule_id: "r-2" } },
      body: {
        pair_account_a: "a-1",
        pair_account_b: "a-2",
        payee_scope_id: null,
        match_field: "payee",
        match_mode: "prefix",
        match_text: "example gym",
        amount_exact: null,
        window_days: 9,
        effective_from: "2026-10-01",
        confirm_links: 2,
      },
    });
  });

  it("lists the links a rule made, newest first, with Unlink", async () => {
    mockApi({
      "GET /rules": ok([transferRule()]),
      "GET /categories": ok([]),
      "GET /accounts": ok(ACCOUNTS),
      "GET /rules/{rule_id}/links": ok([
        { kind: "merge", transaction_id: "t-2", merge_id: null, date: "2026-11-30", amount: "45.00", linked_at: "2026-11-30T09:00:00Z" },
        { kind: "split", transaction_id: "t-1", merge_id: "m-1", date: "2026-11-01", amount: "200.00", linked_at: "2026-11-01T09:00:00Z" },
      ]),
      "POST /transactions/{tx_id}/unlink-transfer": ok({}),
      "DELETE /merges/{merge_id}": ok({}),
    });
    const { user } = renderRules("/settings/rules/transfers");
    await rowAction(user, await screen.findByRole("listitem", { name: /Link transfers between/ }), "Show its links");
    const rows = await screen.findAllByRole("row");
    expect(rows[1]).toHaveTextContent("Linked as a transfer");
    expect(rows[2]).toHaveTextContent("Matched to a split entry");
    await user.click(within(rows[1]).getByRole("button", { name: "Unlink" }));
    expect(apiMock.POST).toHaveBeenCalledWith("/transactions/{tx_id}/unlink-transfer", {
      params: { path: { tx_id: "t-2" } },
    });
    await user.click(within(rows[2]).getByRole("button", { name: "Undo match" }));
    expect(apiMock.DELETE).toHaveBeenCalledWith("/merges/{merge_id}", { params: { path: { merge_id: "m-1" } } });
  });

  it("resumes a paused transfer rule after confirming what it would link", async () => {
    let calls = 0;
    mockApi({
      "GET /rules": ok([transferRule({ state: "disabled" })]),
      "GET /categories": ok([]),
      "GET /accounts": ok(ACCOUNTS),
      "POST /rules/{rule_id}/state": () =>
        ++calls === 1
          ? fail(422, "activating this transfer_link rule would link 1 historical pair(s) with legs up to 5 days apart; re-send with confirm_links=1 to proceed")
          : ok(transferRule()),
    });
    const { user } = renderRules("/settings/rules/transfers");
    await rowAction(user, await screen.findByRole("listitem", { name: /Link transfers between/ }), "Resume");
    await user.click(await screen.findByRole("button", { name: "Link 1 pair and activate" }));
    expect(apiMock.POST).toHaveBeenLastCalledWith("/rules/{rule_id}/state", {
      params: { path: { rule_id: "r-2" } },
      body: { state: "active", confirm_links: 1 },
    });
  });
});
