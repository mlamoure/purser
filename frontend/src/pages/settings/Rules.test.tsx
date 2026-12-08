import { screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { apiMock, fail, mockApi, ok } from "../../test/api";
import { accountOut } from "../../test/fixtures";
import { renderWithProviders } from "../../test/render";
import Rules from "./Rules";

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
  it("groups the rules, reads a transfer rule as a sentence and a categorize rule in words", async () => {
    mockApi({
      "GET /rules": ok([rule({}), transferRule()]),
      "GET /categories": ok([
        accountOut({ id: "c-1", name: "Fitness", path: "expenses.fitness", type: "category_expense", is_virtual: true }),
      ]),
      "GET /accounts": ok(ACCOUNTS),
    });
    renderWithProviders(<Rules />);

    expect(await screen.findByRole("heading", { name: "Transfers" })).toBeInTheDocument();
    const item = screen.getByRole("listitem", { name: /Link transfers between Checking and Savings/ });
    expect(within(item).getByText("Linked 3 times · last on Nov 30, 2026")).toBeInTheDocument();
    expect(within(item).getByText("Active")).toBeInTheDocument();
    expect(within(item).getByRole("button", { name: "Pause" })).toBeInTheDocument();

    const categorize = screen.getByRole("heading", { name: "Categorize" }).closest("div")!;
    const row = (await within(categorize).findByText('On Checking, payee contains "acme"')).closest("tr")!;
    expect(await within(row).findByText("Category Fitness")).toBeInTheDocument();
    const stored = within(row).getByText("As stored").closest("details")!;
    expect(stored).toHaveTextContent('account in assets.checking AND payee contains "acme" -> expenses.fitness');
    expect(screen.getByRole("heading", { name: "Rename" })).toBeInTheDocument();
    expect(screen.queryByText("transfer_link")).not.toBeInTheDocument();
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
    const { user } = renderWithProviders(<Rules />, { route: "/settings/rules?rule=r-2" });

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
    const { user } = renderWithProviders(<Rules />);
    await user.click(await screen.findByRole("button", { name: "Its links" }));
    const rows = await screen.findAllByRole("row");
    expect(rows[1]).toHaveTextContent("Linked as a transfer");
    expect(rows[2]).toHaveTextContent("Settled a split entry");
    await user.click(within(rows[1]).getByRole("button", { name: "Unlink" }));
    expect(apiMock.POST).toHaveBeenCalledWith("/transactions/{tx_id}/unlink-transfer", {
      params: { path: { tx_id: "t-2" } },
    });
    await user.click(within(rows[2]).getByRole("button", { name: "Unmerge" }));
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
    const { user } = renderWithProviders(<Rules />);
    await user.click(await screen.findByRole("button", { name: "Resume" }));
    await user.click(await screen.findByRole("button", { name: "Link 1 pair and activate" }));
    expect(apiMock.POST).toHaveBeenLastCalledWith("/rules/{rule_id}/state", {
      params: { path: { rule_id: "r-2" } },
      body: { state: "active", confirm_links: 1 },
    });
  });
});
