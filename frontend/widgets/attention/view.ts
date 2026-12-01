/* Needs attention widget view (#720, #750; decisions 149 and 154): the
 * needs_attention tool's types, in its order, with the level setting their
 * colour (problems in the warning colour, recommendations and what was done
 * quieter, after their level's title), and their cards, one button per entry in an item's actions. A
 * click calls that exact tool with those exact arguments through the host
 * (callServerTool, guardrail 11), so scope, audit and disclosure are the
 * tool's own. An action that needs a category shows a picker fed by
 * list_categories; one that needs something the widget cannot offer (the
 * bank row that paid a bill) opens the item in Purser instead. A decided
 * card stays in place, marked with what was decided, with Undo only where
 * an existing tool undoes it (a category set here). After each decision the
 * model is told what was decided by group, id and label: never a payee, a
 * description or an amount. When the tool was called with withhold, the
 * widget reads the withheld fields for the person through the app-only
 * attention_details tool. Themed through theme.css variables alone
 * (guardrail 9); kept apart from main.ts so it renders in vitest. */

import type {
  AttentionAction,
  AttentionDetail,
  AttentionGroup,
  AttentionItem,
  AttentionLevelKey,
  NeedsAttentionResult,
} from "../lib/contracts";
import type { DisplayMode, ToolOutcome, WidgetHost } from "../lib/host";
import { clear, estimate, h, money, shortDate } from "../lib/kit";

/** Recommendations and what was done: never counted, drawn quieter. */
const quiet = (level: AttentionLevelKey) => level === "recommended" || level === "done";
const REASONS: Record<string, string> = {
  uncategorized: "no category",
  reconciliation_adjustment: "reconciliation adjustment",
};

interface Decision {
  label: string;
  group: string;
  /** The call that undoes it, when an existing tool can. */
  undo?: AttentionAction;
  undone?: boolean;
}

/** What this widget instance remembers across re-renders: decisions made,
 * withheld fields read for the person, categories, open pickers, errors. */
interface State {
  decided: Map<string, Decision>;
  details: Map<string, AttentionDetail>;
  detailsAsked: Set<string>;
  categories: string[] | null;
  picking: string | null;
  /** The category chosen in the open picker (kept across redraws). */
  choice: string;
  busy: string | null;
  errors: Map<string, string>;
  mode: DisplayMode;
}

const fresh = (): State => ({
  decided: new Map(),
  details: new Map(),
  detailsAsked: new Set(),
  categories: null,
  picking: null,
  choice: "",
  busy: null,
  errors: new Map(),
  mode: "inline",
});

let state = fresh();

/** Forget every decision (a new conversation turn's fresh widget; tests). */
export function resetState(): void {
  state = fresh();
}

/** "expenses.dining.coffee" -> "Dining › Coffee": the path's words. */
export function categoryLabel(path: string): string {
  const parts = path.split(".").slice(1);
  const words = (parts.length ? parts : [path]).map(
    (p) => p.charAt(0).toUpperCase() + p.slice(1).replace(/_/g, " "),
  );
  return words.join(" › ");
}

/** The text the model is told after a decision: group, id and label per
 * decision, nothing the call could have withheld. */
export function modelNote(decided: Map<string, Decision>): string {
  const lines = [...decided.entries()].map(
    ([id, d]) => `${d.group} ${id}: ${d.label}${d.undone ? " (undone)" : ""}`,
  );
  return `Decided in the Needs attention widget: ${lines.join("; ")}.`;
}

function itemWithDetails(item: AttentionItem): AttentionItem {
  const extra = state.details.get(item.id);
  return extra ? { ...item, ...extra } : item;
}

function title(item: AttentionItem, withheld: boolean): string {
  const text = item.headline ?? item.description ?? item.payee ?? item.label;
  if (text) return text;
  return withheld ? "Details withheld from the agent" : "Expected payment";
}

function metaLine(item: AttentionItem, group: string): string {
  const parts: string[] = [];
  if (item.headline === undefined && item.payee && item.description) parts.push(item.payee);
  if (item.account) parts.push(item.account);
  if (group === "confirmed_automatically") {
    if ("posted_amount" in item) parts.push(money(item.posted_amount));
    if (item.posted_date) parts.push(shortDate(item.posted_date));
    if (item.variance && item.variance !== "0.00") parts.push(`${money(item.variance, { sign: true })} difference`);
    return parts.join(" · ");
  }
  if ("amount" in item) parts.push(item.estimated ? estimate(item.amount) : money(item.amount));
  if (item.date) parts.push(group === "late_bills" ? `expected ${shortDate(item.date)}` : shortDate(item.date));
  if (item.aging_days) parts.push(`${item.aging_days} day${item.aging_days === 1 ? "" : "s"} ago`);
  if (item.reason) parts.push(REASONS[item.reason] ?? item.reason);
  if (item.paused) parts.push("scheduled transaction paused");
  return parts.join(" · ");
}

function levelTitle(data: NeedsAttentionResult, key: AttentionLevelKey): string {
  return data.levels.find((l) => l.key === key)?.title ?? key;
}

/** "7 items need attention: 2 problems, 5 to decide", from the levels the
 * tool counted; all clear when nothing counts. */
export function summaryLine(data: NeedsAttentionResult): string {
  if (!data.total) return "All clear: nothing needs a decision.";
  const parts = data.levels
    .filter((l) => l.counted > 0)
    .map((l) => (l.key === "problem" ? `${l.counted} problem${l.counted === 1 ? "" : "s"}` : `${l.counted} ${l.title.toLowerCase()}`));
  const head = `${data.total} item${data.total === 1 ? "" : "s"} need${data.total === 1 ? "s" : ""} attention`;
  return parts.length ? `${head}: ${parts.join(", ")}` : head;
}

async function call(host: WidgetHost, action: AttentionAction, args: Record<string, unknown>): Promise<ToolOutcome> {
  if (host.act) return host.act(action.tool, args);
  const data = await host.callTool<unknown>(action.tool, args);
  return { ok: data !== null, data };
}

/** The undo an existing tool offers for a decision just made: a category
 * set here goes back to the category the row had (update_transaction on
 * the row the edit returned). Nothing else can be undone through MCP. */
function undoFor(item: AttentionItem, action: AttentionAction, outcome: ToolOutcome): AttentionAction | undefined {
  if (action.tool !== "update_transaction" || !item.category) return undefined;
  const row = (outcome.data as { id?: string } | null)?.id;
  if (!row) return undefined;
  return { label: "Undo", tool: "update_transaction", arguments: { transaction_id: row, category: item.category } };
}

export function render(data: NeedsAttentionResult, host: WidgetHost): void {
  const root = document.getElementById("root") ?? document.body;
  const rerender = () => render(data, host);
  const withheld = (data.withheld?.length ?? 0) > 0;

  if (withheld && !host.demo) void loadDetails(data, host, rerender);

  const decide = async (group: string, item: AttentionItem, action: AttentionAction, args: Record<string, unknown>) => {
    state.busy = item.id;
    state.errors.delete(item.id);
    rerender();
    const outcome = await call(host, action, args);
    state.busy = null;
    state.picking = null;
    if (outcome.ok) {
      state.decided.set(item.id, { label: action.label, group, undo: undoFor(item, action, outcome) });
      host.tellModel(modelNote(state.decided));
    } else {
      state.errors.set(item.id, outcome.error || "That did not go through. Open it in Purser to finish.");
    }
    rerender();
  };

  const undo = async (item: AttentionItem, decision: Decision) => {
    if (!decision.undo) return;
    state.busy = item.id;
    rerender();
    const outcome = await call(host, decision.undo, decision.undo.arguments);
    state.busy = null;
    if (outcome.ok) {
      decision.undone = true;
      decision.undo = undefined;
      host.tellModel(modelNote(state.decided));
    } else {
      state.errors.set(item.id, outcome.error || "Undo did not go through.");
    }
    rerender();
  };

  const open = (url: string) => {
    if (host.openLink) void host.openLink(url);
    else window.open(url, "_blank", "noopener");
  };

  const pick = async (item: AttentionItem) => {
    state.picking = item.id;
    state.choice = "";
    rerender();
    if (state.categories === null) {
      const out = await host.callTool<{ result: string[] }>("list_categories", {});
      state.categories = (out?.result ?? []).filter((p) => p.startsWith("expenses") || p.startsWith("income"));
      rerender();
    }
  };

  const modes = host.displayModes?.() ?? [];
  const toggleMode = async () => {
    const want: DisplayMode = state.mode === "fullscreen" ? "inline" : "fullscreen";
    const got = await host.requestDisplayMode?.(want);
    if (got) state.mode = got;
    rerender();
  };

  const header = h(
    "div",
    { style: "display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;" },
    h(
      "div",
      {},
      h("h2", { style: "margin:0;font-size:16px;font-weight:500;" }, "Needs attention"),
      h(
        "p",
        { class: "attention-summary", style: "margin:2px 0 0;font-size:13px;color:var(--text-secondary);" },
        summaryLine(data),
      ),
    ),
    modes.includes("fullscreen")
      ? h("button", { class: "pill", onclick: () => void toggleMode() }, state.mode === "fullscreen" ? "Exit full screen" : "Full screen")
      : null,
  );

  const groups: HTMLElement[] = [];
  data.groups.forEach((g, i) => {
    // A quieter level starts under its title (Recommendations, Done for you).
    if (quiet(g.level) && (i === 0 || data.groups[i - 1].level !== g.level)) {
      const level = data.levels.find((l) => l.key === g.level);
      if (level)
        groups.push(
          h(
            "p",
            {
              class: "attention-level",
              style: "margin:16px 0 0;font-size:11px;font-weight:500;letter-spacing:0.05em;text-transform:uppercase;color:var(--text-muted);",
            },
            level.title,
          ),
        );
    }
    groups.push(groupCard(g));
  });

  function groupCard(group: AttentionGroup): HTMLElement {
    const items = group.items.map((item) => itemCard(group.key, itemWithDetails(item)));
    const left = group.count - group.items.length;
    const problem = group.level === "problem";
    const soft = quiet(group.level);
    const accounts = group.accounts ?? [];
    const otherAccounts = (group.account_count ?? accounts.length) - accounts.length;
    return h(
      "section",
      {
        class: "card attention-group",
        "data-group": group.key,
        "data-level": group.level,
        style: `margin-top:12px;padding:0.75rem 1rem;${soft ? "background:transparent;border-style:dashed;" : ""}`,
      },
      h(
        "div",
        { style: "display:flex;align-items:center;gap:8px;flex-wrap:wrap;" },
        problem
          ? h("span", {
              "aria-hidden": "true",
              style: "width:8px;height:8px;border-radius:50%;background:var(--text-warning);flex:none;",
            })
          : null,
        h(
          "h3",
          { style: `margin:0;font-size:14px;font-weight:500;${soft ? "color:var(--text-secondary);" : ""}` },
          problem ? h("span", { class: "sr-only" }, `${levelTitle(data, "problem")}: `) : null,
          group.title,
        ),
        h("span", { class: `badge ${problem ? "badge-warning" : "banner-muted"}` }, String(group.count)),
      ),
      h("p", { style: "margin:4px 0 0;font-size:12px;color:var(--text-muted);" }, group.help),
      group.days !== undefined
        ? h(
            "p",
            { class: "attention-window", style: "margin:4px 0 0;font-size:12px;color:var(--text-secondary);" },
            `${group.counted} in the last ${group.days} days · ${group.count} in all`,
          )
        : null,
      ...items,
      // Accounts with rows: each opens its register in Purser.
      accounts.length
        ? h(
            "div",
            { class: "attention-accounts", style: "display:flex;flex-wrap:wrap;gap:6px;margin-top:10px;align-items:center;" },
            ...accounts.map((a) =>
              h(
                "button",
                { class: "pill", onclick: () => open(a.url) },
                `${a.name}: ${a.count} ${group.key === "agent_proposals" ? (a.count === 1 ? "proposal" : "proposals") : "to review"}`,
              ),
            ),
            otherAccounts > 0
              ? h("span", { style: "font-size:12px;color:var(--text-muted);" }, `and ${otherAccounts} more account${otherAccounts === 1 ? "" : "s"}`)
              : null,
          )
        : null,
      left > 0
        ? h(
            "button",
            { class: "pill attention-more", style: "margin-top:8px;", onclick: () => open(group.url) },
            `${left} more in Purser`,
          )
        : null,
    );
  }

  function itemCard(group: string, item: AttentionItem): HTMLElement {
    const decision = state.decided.get(item.id);
    const busy = state.busy === item.id;
    const error = state.errors.get(item.id);
    const controls: (HTMLElement | null)[] = [];
    if (decision) {
      controls.push(
        h(
          "span",
          { role: "status", class: "badge badge-success attention-decided" },
          decision.undone ? `${decision.label} undone` : `✓ ${decision.label}`,
        ),
      );
      if (decision.undo && !decision.undone)
        controls.push(
          h("button", { class: "pill", disabled: busy, onclick: () => void undo(item, decision) }, "Undo"),
        );
    } else if (state.picking === item.id) {
      const action = item.actions.find((a) => a.needs?.includes("category"));
      const select = h(
        "select",
        { "aria-label": "Category", style: "font:inherit;font-size:12px;padding:3px 6px;border-radius:6px;border:0.5px solid var(--border);background:var(--surface-2);color:var(--text-primary);max-width:100%;" },
        h("option", { value: "" }, state.categories === null ? "Loading categories…" : "Choose a category"),
        ...(state.categories ?? []).map((path) =>
          h("option", { value: path, selected: path === state.choice }, categoryLabel(path)),
        ),
      ) as HTMLSelectElement;
      select.addEventListener("change", () => {
        state.choice = select.value;
      });
      controls.push(
        select,
        h(
          "button",
          {
            class: "pill active",
            disabled: busy,
            onclick: () => {
              if (action && select.value) void decide(group, item, action, { ...action.arguments, category: select.value });
            },
          },
          action?.label ?? "Set category",
        ),
        h("button", { class: "pill", onclick: () => { state.picking = null; rerender(); } }, "Cancel"),
      );
    } else {
      item.actions.forEach((action, index) => {
        const needs = action.needs ?? [];
        // The first action is the card's main decision, as on the Dashboard.
        const cls = `pill attention-action${index === 0 ? " active" : ""}`;
        if (needs.length === 0) {
          controls.push(
            h("button", { class: cls, disabled: busy, onclick: () => void decide(group, item, action, action.arguments) }, action.label),
          );
        } else if (needs.length === 1 && needs[0] === "category") {
          controls.push(h("button", { class: cls, disabled: busy, onclick: () => void pick(item) }, `${action.label}…`));
        } else {
          // A value the widget cannot offer (the bank row that paid a bill):
          // the Purser UI has the picker for it.
          controls.push(
            h(
              "button",
              { class: cls, title: "Opens this item in Purser to choose", onclick: () => open(item.url) },
              `${action.label}…`,
            ),
          );
        }
      });
    }
    controls.push(
      h("button", { class: "pill attention-open", onclick: () => open(item.url) }, "Open in Purser"),
    );
    return h(
      "div",
      {
        class: "attention-item",
        "data-item": item.id,
        style: `margin-top:10px;padding-top:10px;border-top:0.5px solid var(--border);${decision && !decision.undone ? "opacity:0.75;" : ""}`,
      },
      h("p", { style: "margin:0;font-size:13px;color:var(--text-primary);" }, title(item, (data.withheld?.length ?? 0) > 0)),
      metaLine(item, group)
        ? h("p", { style: "margin:2px 0 0;font-size:12px;color:var(--text-secondary);" }, metaLine(item, group))
        : null,
      h("div", { style: "display:flex;flex-wrap:wrap;gap:6px;margin-top:8px;align-items:center;" }, ...controls),
      error ? h("p", { role: "alert", style: "margin:6px 0 0;font-size:12px;color:var(--text-danger);" }, error) : null,
    );
  }

  clear(root);
  root.append(
    h(
      "div",
      // Its own page colour: a host's frame may be white in a dark theme.
      {
        class: "attention",
        style: `padding:0.75rem;font-size:13px;background:var(--page);color:var(--text-primary);${state.mode === "fullscreen" ? "min-height:100vh;" : ""}`,
      },
      header,
      ...groups,
      data.truncated
        ? h("p", { style: "margin:10px 0 0;font-size:12px;color:var(--text-muted);" }, "Some items are not shown here; Purser has them all.")
        : null,
    ),
  );
}

/** Read the withheld fields for the person (once per item): through the
 * app-only attention_details tool, so on a host that honours tool
 * visibility they never enter the model's context. */
async function loadDetails(data: NeedsAttentionResult, host: WidgetHost, rerender: () => void): Promise<void> {
  const ids = data.groups.flatMap((g) => g.items.map((i) => i.id)).filter((id) => !state.detailsAsked.has(id));
  if (!ids.length) return;
  for (const id of ids) state.detailsAsked.add(id);
  const account = host.toolInput?.()?.account;
  const out = await host.callTool<{ items: AttentionDetail[] }>("attention_details", {
    ids,
    ...(typeof account === "string" && account ? { account } : {}),
  });
  if (!out?.items?.length) return;
  for (const detail of out.items) state.details.set(detail.id, detail);
  rerender();
}
