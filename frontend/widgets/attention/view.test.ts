/* Needs attention widget view (#720): every kind renders, a click issues
 * exactly the item's action, `needs` handling (a category picker; Open in
 * Purser for a bank row), the decided state with Undo only where a tool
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
    expect(getByText(root, "7 items need attention: 2 problems, 5 to decide")).toBeTruthy();
    expect(getByText(item(1), "Example Water Co")).toBeTruthy();
    expect(item(1).textContent).toContain("expected Nov 24");
    expect(item(1).textContent).toContain("4 days ago");
    expect(getByText(item(2), /Example Power/)).toBeTruthy();
    expect(item(5).textContent).toContain("no category");
    // One button per action, plus Open in Purser on every card.
    const labels = (n: number) => [...item(n).querySelectorAll("button")].map((b) => b.textContent);
    expect(labels(1)).toEqual(["Mark paid…", "Skip", "Open in Purser"]);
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
    expect(getByText(root, DEMO.groups[2].help)).toBeTruthy();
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
    expect(host.openLink).toHaveBeenCalledWith(DEMO.groups[3].accounts![0].url);
    // Agent proposals arrive with accounts and no items: still a way to all of them.
    const proposals = root.querySelector('[data-group="agent_proposals"]') as HTMLElement;
    expect([...proposals.querySelectorAll("button")].map((b) => b.textContent)).toEqual([
      "Savings: 2 proposals",
      "2 more in Purser",
    ]);
    fireEvent.click(getByRole(proposals, "button", { name: "2 more in Purser" }));
    expect(host.openLink).toHaveBeenLastCalledWith(DEMO.groups[4].url);
    fireEvent.click(getByRole(proposals, "button", { name: "Savings: 2 proposals" }));
    expect(host.openLink).toHaveBeenLastCalledWith(expect.stringContaining("&status=pending"));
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
    fireEvent.click(getByRole(item(2), "button", { name: "Confirm" }));
    await waitFor(() => expect(getByText(item(2), "✓ Confirm")).toBeTruthy());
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
    fireEvent.click(getByRole(item(1), "button", { name: "Mark paid…" }));
    expect(act).not.toHaveBeenCalled();
    expect(host.openLink).toHaveBeenCalledWith(DEMO.groups[0].items[0].url);
  });

  it("tells the model what was decided by group, id and label only", async () => {
    const { host } = fakeHost();
    render(DEMO, host);
    fireEvent.click(getByRole(item(1), "button", { name: "Skip" }));
    await waitFor(() => expect(host.tellModel).toHaveBeenCalledTimes(1));
    fireEvent.click(getByRole(item(6), "button", { name: "Accept" }));
    await waitFor(() => expect(host.tellModel).toHaveBeenCalledTimes(2));
    const text = vi.mocked(host.tellModel).mock.calls[1][0];
    expect(text).toBe(
      `Decided in the Needs attention widget: late_bills ${ID(1)}: Skip; reconciliation_adjustments ${ID(6)}: Accept.`,
    );
    for (const secret of PRIVATE) expect(text).not.toContain(secret);
  });

  it("shows a refusal on the card and keeps its buttons", async () => {
    const { host, act } = fakeHost();
    act.mockResolvedValueOnce({ ok: false, data: null, error: "proposal already decided" });
    render(DEMO, host);
    fireEvent.click(getByRole(item(2), "button", { name: "Confirm" }));
    await waitFor(() => expect(getByRole(item(2), "alert").textContent).toBe("proposal already decided"));
    expect(getByRole(item(2), "button", { name: "Confirm" })).toBeTruthy();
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
