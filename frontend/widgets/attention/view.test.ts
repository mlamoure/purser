/* Needs attention widget view (#720): every kind renders, a click issues
 * exactly the item's action, `needs` handling (a category picker; Open in
 * Purser for a bank row; a combination's own Merge), the decided state with Undo only where a tool
 * undoes it, the model-context text, withheld details read through the
 * app-only tool, failures, and the full-screen button. */

import { fireEvent, getByRole, getByText, queryByRole, waitFor } from "@testing-library/dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { NeedsAttentionResult } from "../lib/contracts";
import type { ToolOutcome, WidgetHost } from "../lib/host";
import { DEMO } from "./demo";
import { categoryLabel, render, resetState, summaryLine } from "./view";

const ID = (n: number) => `00000000-0000-4000-8000-${String(n).padStart(12, "0")}`;
// Everything the fixture carries that withhold could leave out.
const PRIVATE = [
  "Example Water Co",
  "Example Power",
  "Example Streaming",
  "Example Market",
  "Reconciliation adjustment",
  "EXAMPLE PLAN CONTRIBUTION",
  "EXAMPLE PAYROLL",
  "600.00",
  "64.00",
  "95.00",
  "15.99",
  "42.18",
  "12.34",
];

function fakeHost(over: Partial<WidgetHost> = {}) {
  const act = vi.fn(async (_name: string, _args: Record<string, unknown>): Promise<ToolOutcome> => ({
    ok: true,
    data: { id: "replacement-row" },
  }));
  const callTool = vi.fn(async (name: string, _args: Record<string, unknown>): Promise<unknown> => {
    if (name === "list_categories") return { result: ["expenses.dining", "expenses.groceries", "assets.checking"] };
    return null;
  });
  const host: WidgetHost = {
    callTool: callTool as WidgetHost["callTool"],
    readResource: vi.fn(async () => null),
    tellModel: vi.fn(),
    demo: false,
    act,
    openLink: vi.fn(async () => true),
    ...over,
  };
  return { host, act, callTool };
}

let root: HTMLElement;
const item = (n: number) => root.querySelector(`[data-item="${ID(n)}"]`) as HTMLElement;

beforeEach(() => {
  resetState();
  root = document.createElement("div");
  root.id = "root";
  document.body.append(root);
});

afterEach(() => {
  root.remove();
});

describe("attention widget", () => {
  it("renders every type with its title, count and cards", () => {
    render(DEMO, fakeHost().host);
    const titles = [...root.querySelectorAll("h3")].map((e) => e.textContent);
    // A problem's title is read after its level's title (never colour alone).
    expect(titles).toEqual(
      DEMO.groups.map((g) => (g.level === "problem" ? `Problems: ${g.title}` : g.title)),
    );
    expect(getByText(root, "7 items need attention: 3 problems, 4 to decide")).toBeTruthy();
    expect(getByText(item(1), "Example Water Co")).toBeTruthy();
    expect(item(1).textContent).toContain("expected Nov 24");
    expect(item(1).textContent).toContain("4 days ago");
    expect(getByText(item(2), /Example Power/)).toBeTruthy();
    expect(item(5).textContent).toContain("no category");
    // One button per action, plus Open in Purser on every card.
    const labels = (n: number) => [...item(n).querySelectorAll("button")].map((b) => b.textContent);
    // A late bill (#1188): the actions that need a bank row or a date open
    // it in Purser; skipping and the reminder are one call each.
    expect(labels(1)).toEqual([
      "Find payment…",
      "Change expected date…",
      "Skip this payment",
      "Remind me tomorrow",
      "Open in Purser",
    ]);
    // An unmatched entry: one action, and its date is not an expectation.
    expect(labels(14)).toEqual(["Find transaction…", "Open in Purser"]);
    expect(item(14).textContent).toContain("Nov 19");
    expect(item(14).textContent).not.toContain("expected");
    expect(labels(3)).toEqual([
      "Create scheduled transaction",
      "Snooze 30d",
      "Reject this one",
      "Never for this payee",
      "Open in Purser",
    ]);
    expect(labels(6)).toEqual(["Accept", "Set category…", "Open in Purser"]);
    expect(getByText(root, "1 more in Purser")).toBeTruthy();
  });

  it("follows the tool's types and levels: order, warning colour, quieter recommendations", () => {
    render(DEMO, fakeHost().host);
    const groups = [...root.querySelectorAll<HTMLElement>(".attention-group")];
    expect(groups.map((g) => g.dataset.group)).toEqual(DEMO.groups.map((g) => g.key));
    const badge = (key: string) => root.querySelector(`[data-group="${key}"] .badge`)!;
    expect(badge("late_bills").className).toContain("badge-warning");
    expect(badge("payment_variations").className).not.toContain("badge-warning");
    // Help lines are the tool's words.
    expect(getByText(root, DEMO.groups[3].help)).toBeTruthy();
    // Recommendations come after their level's title, drawn quieter.
    const level = root.querySelector(".attention-level")!;
    expect(level.textContent).toBe("Recommendations");
    expect(level.nextElementSibling?.getAttribute("data-group")).toBe("recommended_schedules");
    expect((level.nextElementSibling as HTMLElement).style.borderStyle).toBe("dashed");
  });

  it("gives uncategorized both numbers and opens each account's rows", () => {
    const { host } = fakeHost();
    render(DEMO, host);
    const uncategorized = root.querySelector('[data-group="uncategorized"]') as HTMLElement;
    expect(uncategorized.querySelector(".attention-window")!.textContent).toBe("1 in the last 90 days · 4 in all");
    expect(getByText(uncategorized, "3 more in Purser")).toBeTruthy();
    fireEvent.click(getByRole(uncategorized, "button", { name: "Card: 4 to review" }));
    expect(host.openLink).toHaveBeenCalledWith(DEMO.groups[5].accounts![0].url);
    fireEvent.click(getByRole(uncategorized, "button", { name: "3 more in Purser" }));
    expect(host.openLink).toHaveBeenLastCalledWith(DEMO.groups[5].url);
  });

  it("gives a type that arrives with accounts and no items a way to all of them", () => {
    const { host } = fakeHost();
    const group = { ...DEMO.groups[5], items: [] };
    render({ ...DEMO, groups: [group] }, host);
    const uncategorized = root.querySelector('[data-group="uncategorized"]') as HTMLElement;
    expect([...uncategorized.querySelectorAll("button")].map((b) => b.textContent)).toEqual([
      "Card: 4 to review",
      "4 more in Purser",
    ]);
    fireEvent.click(getByRole(uncategorized, "button", { name: "4 more in Purser" }));
    expect(host.openLink).toHaveBeenLastCalledWith(group.url);
  });

  it("sums up from the counted levels, all clear when nothing counts", () => {
    expect(summaryLine({ total: 1, levels: [{ key: "decide", title: "To decide", help: "", count: 3, counted: 1 }], groups: [], truncated: false })).toBe(
      "1 item needs attention: 1 to decide",
    );
    expect(summaryLine({ total: 0, levels: [{ key: "recommended", title: "Recommendations", help: "", count: 2, counted: 0 }], groups: [], truncated: false })).toBe(
      "All clear: nothing needs a decision.",
    );
  });

  it("draws a kind it does not know with its headline and Open in Purser only", () => {
    const { host } = fakeHost();
    render(DEMO, host);
    const unknown = item(4);
    expect(getByText(unknown, /A kind this widget does not know/)).toBeTruthy();
    expect([...unknown.querySelectorAll("button")].map((b) => b.textContent)).toEqual(["Open in Purser"]);
    fireEvent.click(getByRole(unknown, "button", { name: "Open in Purser" }));
    expect(host.openLink).toHaveBeenCalledWith(DEMO.groups.find((g) => g.key === "loyalty_offer")!.items[0].url);
  });

  it("a click issues exactly the item's action and leaves the card decided", async () => {
    const { host, act } = fakeHost();
    render(DEMO, host);
    fireEvent.click(getByRole(item(2), "button", { name: "Confirm match" }));
    await waitFor(() => expect(getByText(item(2), "✓ Confirm match")).toBeTruthy());
    expect(act).toHaveBeenCalledTimes(1);
    expect(act).toHaveBeenCalledWith("decide_suggestion", { suggestion_id: ID(2), decision: "accept" });
    // Decided: no decisions left on the card, no Undo (no MCP tool undoes it), still linkable.
    expect(queryByRole(item(2), "button", { name: "Not this one" })).toBeNull();
    expect(queryByRole(item(2), "button", { name: "Undo" })).toBeNull();
    expect(getByRole(item(2), "button", { name: "Open in Purser" })).toBeTruthy();
    // Every other card is untouched.
    expect(getByRole(item(3), "button", { name: "Snooze 30d" })).toBeTruthy();

    fireEvent.click(getByRole(item(3), "button", { name: "Never for this payee" }));
    await waitFor(() => expect(getByText(item(3), "✓ Never for this payee")).toBeTruthy());
    expect(act).toHaveBeenLastCalledWith("decide_suggestion", {
      suggestion_id: ID(3),
      decision: "reject",
      reject_scope: "counterparty",
    });
  });

  it("a category action shows a picker fed by list_categories, then sets it and offers Undo", async () => {
    const { host, act, callTool } = fakeHost();
    render(DEMO, host);
    fireEvent.click(getByRole(item(5), "button", { name: "Set category…" }));
    expect(callTool).toHaveBeenCalledWith("list_categories", {});
    const picker = () => getByRole(item(5), "combobox", { name: "Category" }) as HTMLSelectElement;
    await waitFor(() => expect(picker().options.length).toBe(3));
    const select = picker();
    expect([...select.options].map((o) => o.textContent)).toEqual(["Choose a category", "Dining", "Groceries"]);
    // Nothing is sent without a choice.
    fireEvent.click(getByRole(item(5), "button", { name: "Set category" }));
    expect(act).not.toHaveBeenCalled();
    fireEvent.change(select, { target: { value: "expenses.groceries" } });
    fireEvent.click(getByRole(item(5), "button", { name: "Set category" }));
    await waitFor(() => expect(getByText(item(5), "✓ Set category")).toBeTruthy());
    expect(act).toHaveBeenCalledWith("update_transaction", { transaction_id: ID(5), category: "expenses.groceries" });

    fireEvent.click(getByRole(item(5), "button", { name: "Undo" }));
    await waitFor(() => expect(getByText(item(5), "Set category undone")).toBeTruthy());
    expect(act).toHaveBeenLastCalledWith("update_transaction", {
      transaction_id: "replacement-row",
      category: "expenses.uncategorized",
    });
  });

  it("an action that needs a bank row opens the item in Purser instead", () => {
    const { host, act } = fakeHost();
    render(DEMO, host);
    fireEvent.click(getByRole(item(1), "button", { name: "Find payment…" }));
    expect(act).not.toHaveBeenCalled();
    expect(host.openLink).toHaveBeenCalledWith(DEMO.groups[0].items[0].url);
    // ...and so does one that needs a date, or an entry's bank row.
    fireEvent.click(getByRole(item(1), "button", { name: "Change expected date…" }));
    fireEvent.click(getByRole(item(14), "button", { name: "Find transaction…" }));
    expect(act).not.toHaveBeenCalled();
    expect(host.openLink).toHaveBeenLastCalledWith(DEMO.groups[1].items[0].url);
  });

  it("tells the model what was decided by group, id and label only", async () => {
    const { host } = fakeHost();
    render(DEMO, host);
    fireEvent.click(getByRole(item(1), "button", { name: "Skip this payment" }));
    await waitFor(() => expect(host.tellModel).toHaveBeenCalledTimes(1));
    fireEvent.click(getByRole(item(6), "button", { name: "Accept" }));
    await waitFor(() => expect(host.tellModel).toHaveBeenCalledTimes(2));
    const text = vi.mocked(host.tellModel).mock.calls[1][0];
    expect(text).toBe(
      `Decided in the Needs attention widget: late_bills ${ID(1)}: Skip this payment; reconciliation_adjustments ${ID(6)}: Accept.`,
    );
    for (const secret of PRIVATE) expect(text).not.toContain(secret);
  });

  it("shows a refusal on the card and keeps its buttons", async () => {
    const { host, act } = fakeHost();
    act.mockResolvedValueOnce({ ok: false, data: null, error: "proposal already decided" });
    render(DEMO, host);
    fireEvent.click(getByRole(item(2), "button", { name: "Confirm match" }));
    await waitFor(() => expect(getByRole(item(2), "alert").textContent).toBe("proposal already decided"));
    expect(getByRole(item(2), "button", { name: "Confirm match" })).toBeTruthy();
    expect(host.tellModel).not.toHaveBeenCalled();
  });

  it("reads withheld fields for the person through attention_details", async () => {
    const hidden: NeedsAttentionResult = {
      ...DEMO,
      withheld: ["payee"],
      groups: [{ ...DEMO.groups[0], items: [{ ...DEMO.groups[0].items[0], payee: "py_abcdefghij" }] }],
    };
    const { host, callTool } = fakeHost({
      toolInput: () => ({ withhold: ["payee"], account: "assets.checking" }),
    });
    callTool.mockImplementation(async (name: string) =>
      name === "attention_details" ? { items: [{ id: ID(1), payee: "Example Water Co" }] } : null,
    );
    render(hidden, host);
    expect(getByText(item(1), "py_abcdefghij")).toBeTruthy();
    await waitFor(() => expect(getByText(item(1), "Example Water Co")).toBeTruthy());
    expect(callTool).toHaveBeenCalledWith("attention_details", { ids: [ID(1)], account: "assets.checking" });
    // Asked once per item, however often the view redraws.
    render(hidden, host);
    expect(callTool.mock.calls.filter(([name]) => name === "attention_details")).toHaveLength(1);
    expect(host.tellModel).not.toHaveBeenCalled();
  });

  it("shows a split entries item's combination with its evidence, named by its account (#1186)", () => {
    render(DEMO, fakeHost().host);
    const card = item(10);
    expect(getByText(card, "Example 401(k)")).toBeTruthy();
    expect(card.textContent).toContain("1 combined match");
    const combination = card.querySelector(".attention-combination") as HTMLElement;
    expect(combination.dataset.row).toBe(ID(11));
    // The bank row, each entry with its days from the row, the total and the difference.
    expect(combination.querySelector("p")!.textContent).toBe("Bank row Nov 16 · EXAMPLE PLAN CONTRIBUTION · $600 · posted");
    expect([...combination.querySelectorAll("li")].map((li) => li.textContent)).toEqual([
      "Nov 14 · EXAMPLE PAYROLL · $400 · 2 days before the row",
      "Nov 14 · EXAMPLE PAYROLL · $200 · 2 days before the row",
    ]);
    expect(combination.lastElementChild!.previousElementSibling!.textContent).toBe(
      "Entries total $600 · difference $0 · same payee",
    );
    // One Merge, on the combination; no Keep, and no button that only opens Purser to choose.
    expect([...card.querySelectorAll("button")].map((b) => b.textContent)).toEqual(["Merge", "Open in Purser"]);
  });

  it("merges the chosen combination through the host: its entries and its row", async () => {
    const { host, act } = fakeHost();
    render(DEMO, host);
    fireEvent.click(getByRole(item(10), "button", { name: "Merge" }));
    await waitFor(() => expect(getByText(item(10), "✓ Merge")).toBeTruthy());
    expect(act).toHaveBeenCalledTimes(1);
    expect(act).toHaveBeenCalledWith("merge_split_entries", {
      account: ID(10),
      entries: [
        { transaction_id: ID(12), line: 1 },
        { transaction_id: ID(13), line: 2 },
      ],
      row_ids: [ID(11)],
    });
    // Decided: no second Merge on the account.
    expect(queryByRole(item(10), "button", { name: "Merge" })).toBeNull();
    expect(host.tellModel).toHaveBeenCalledWith(
      `Decided in the Needs attention widget: split_entries ${ID(10)}: Merge.`,
    );
  });

  it("sends each combination's own values, counts the ones not shown, and says what the bank undid", () => {
    const { host, act } = fakeHost();
    const split = DEMO.groups.find((g) => g.key === "split_entries")!;
    const first = split.items[0].combinations![0];
    const second = {
      ...first,
      row: { ...first.row, transaction_id: ID(21), date: "2026-11-30" },
      entries: [
        { transaction_id: ID(22), line: 3, date: "2026-12-01", memo: "Match", amount: "350.00", days_from_row: 1 },
        { transaction_id: ID(23), line: 1, date: "2026-11-30", amount: "250.00", days_from_row: 0 },
      ],
      same_payee: false,
    };
    const item10 = { ...split.items[0], combinations: [first, second], combination_count: 5, undone: 1 };
    render({ ...DEMO, groups: [{ ...split, items: [item10] }] }, host);
    expect(item(10).textContent).toContain(
      "5 combined matches · the first 2 shown · 1 merge undone by the bank's change of a pending row",
    );
    const cards = [...item(10).querySelectorAll<HTMLElement>(".attention-combination")];
    expect(cards).toHaveLength(2);
    expect([...cards[1].querySelectorAll("li")].map((li) => li.textContent)).toEqual([
      "Dec 1 · Match · $350 · 1 day after the row",
      "Nov 30 · $250 · the same day as the row",
    ]);
    expect(cards[1].textContent).not.toContain("same payee");
    fireEvent.click(getByRole(cards[1], "button", { name: "Merge" }));
    expect(act).toHaveBeenCalledWith("merge_split_entries", {
      account: ID(10),
      entries: [
        { transaction_id: ID(22), line: 3 },
        { transaction_id: ID(23), line: 1 },
      ],
      row_ids: [ID(21)],
    });
  });

  it("offers no Merge on an item that only reports merges the bank undid", () => {
    const split = DEMO.groups.find((g) => g.key === "split_entries")!;
    const undoneOnly = { ...split.items[0], combinations: [], undone: 2, actions: [] };
    render({ ...DEMO, groups: [{ ...split, items: [undoneOnly] }] }, fakeHost().host);
    expect(item(10).textContent).toContain("2 merges undone by the bank's change of a pending row");
    expect([...item(10).querySelectorAll("button")].map((b) => b.textContent)).toEqual(["Open in Purser"]);
  });

  it("offers full screen only when the host does", async () => {
    render(DEMO, fakeHost().host);
    expect(queryByRole(root, "button", { name: "Full screen" })).toBeNull();
    const requestDisplayMode = vi.fn(async () => "fullscreen" as const);
    render(DEMO, fakeHost({ displayModes: () => ["inline", "fullscreen"], requestDisplayMode }).host);
    fireEvent.click(getByRole(root, "button", { name: "Full screen" }));
    expect(requestDisplayMode).toHaveBeenCalledWith("fullscreen");
    await waitFor(() => expect(getByRole(root, "button", { name: "Exit full screen" })).toBeTruthy());
  });

  it("names categories by their words", () => {
    expect(categoryLabel("expenses.dining.coffee")).toBe("Dining › Coffee");
    expect(categoryLabel("income")).toBe("Income");
  });
});
