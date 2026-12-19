import { useEffect, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import type { components } from "../api/schema";
import { api, errorDetail } from "../lib/api";
import { useAgentUi } from "./AgentProvider";
import { PICKABLE, pickedItem } from "./Pickable";
import { pickKey, type Anchor, type PickableElement } from "./types";

type Ref = Pick<components["schemas"]["ResolvedRef"], "kind" | "id">;
export type Target = Anchor | Ref;

const SCOPE = ["account_id", "group", "tax_treatment", "symbol", "lot_id"] as const;

/** The same investment scope: a figure or breakdown is found again on the
 * page whatever period it now shows. */
function sameScope(actual: Partial<Record<(typeof SCOPE)[number], string | null>>, wanted: typeof actual) {
  return SCOPE.every((key) => (actual[key] ?? null) === (wanted[key] ?? null));
}

function matches(actual: Anchor, wanted: Target): boolean {
  if ("id" in wanted) {
    switch (wanted.kind) {
      case "transaction": return actual.kind === "transaction" && actual.transaction_id === wanted.id;
      case "account": return actual.kind === "account" && actual.account_id === wanted.id && !actual.field;
      case "budget": return actual.kind === "budget_line" && actual.budget_id === wanted.id;
      case "schedule": return actual.kind === "schedule_item" && actual.schedule_id === wanted.id && !actual.occurrence_date;
      case "lot": return actual.kind === "lot" && actual.lot_id === wanted.id;
      default: return false;
    }
  }
  switch (wanted.kind) {
    case "transaction": return actual.kind === "transaction" && actual.transaction_id === wanted.transaction_id;
    case "account": return actual.kind === "account" && actual.account_id === wanted.account_id && actual.field === wanted.field;
    case "budget_line":
      return actual.kind === "budget_line" && actual.budget_id === wanted.budget_id &&
        actual.category === wanted.category && actual.period === wanted.period;
    case "schedule_item":
      return actual.kind === "schedule_item" && actual.schedule_id === wanted.schedule_id &&
        (actual.occurrence_date ?? null) === (wanted.occurrence_date ?? null);
    case "chart":
      return actual.kind === "chart" && actual.chart === wanted.chart &&
        (actual.account_id ?? null) === (wanted.account_id ?? null) &&
        (actual.budget_id ?? null) === (wanted.budget_id ?? null) &&
        (actual.category ?? null) === (wanted.category ?? null) &&
        (actual.group ?? null) === (wanted.group ?? null) &&
        (actual.tax_treatment ?? null) === (wanted.tax_treatment ?? null) &&
        (actual.symbol ?? null) === (wanted.symbol ?? null) &&
        JSON.stringify(actual.range) === JSON.stringify(wanted.range);
    case "figure": return actual.kind === "figure" && actual.figure === wanted.figure && sameScope(actual, wanted);
    case "performance_breakdown":
      return actual.kind === "performance_breakdown" && actual.by === wanted.by &&
        (actual.row ?? null) === (wanted.row ?? null) && sameScope(actual, wanted);
    case "holding":
      return actual.kind === "holding" && actual.symbol === wanted.symbol &&
        (actual.account_id ?? null) === (wanted.account_id ?? null) &&
        (actual.tax_treatment ?? null) === (wanted.tax_treatment ?? null);
    case "lot":
      return actual.kind === "lot" && actual.account_id === wanted.account_id &&
        actual.symbol === wanted.symbol && (actual.lot_id ?? null) === (wanted.lot_id ?? null);
    case "allocation":
      // A fund has no element of its own: the Unclassified card lists it.
      return actual.kind === "allocation" && actual.view === wanted.view &&
        (actual.asset_class ?? null) === (wanted.asset_class ?? null) &&
        sameScope({ ...actual, symbol: null }, { ...wanted, symbol: null }) &&
        (actual.symbol == null || actual.symbol === wanted.symbol);
    case "tax_summary":
      // The year is the page's view state, as a figure's period is.
      return actual.kind === "tax_summary" && (actual.part ?? null) === (wanted.part ?? null) &&
        (actual.view ?? null) === (wanted.view ?? null) && sameScope(actual, wanted);
    case "sale":
      return actual.kind === "sale" && (actual.disposition_id ?? null) === (wanted.disposition_id ?? null) &&
        (actual.event_id ?? null) === (wanted.event_id ?? null);
    case "sell_estimate":
      // The "What if I sell" dialog, while it shows the same scenario.
      return actual.kind === "sell_estimate" && actual.position_id === wanted.position_id &&
        actual.quantity === wanted.quantity && (actual.method ?? null) === (wanted.method ?? null) &&
        JSON.stringify(actual.lots ?? null) === JSON.stringify(wanted.lots ?? null);
    case "page": return false;
  }
}

const holdingPage = (account: string, symbol: string) =>
  "/accounts/" + encodeURIComponent(account) + "/holdings/" + encodeURIComponent(symbol);

/** The holding page of a position (an open holding), else Investments. */
async function positionPath(position: string, signal: AbortSignal) {
  const { data } = await api.GET("/holdings", { signal });
  const holding = data?.find((item) => item.position_id === position);
  return holding ? holdingPage(holding.account_id, holding.symbol) : "/investments";
}

export function targetElement(target: Target): PickableElement | undefined {
  if ("id" in target && target.kind === "category") return document.getElementById("category-" + target.id) ?? undefined;
  for (const element of document.querySelectorAll<PickableElement>(PICKABLE)) {
    if (!element.getClientRects().length) continue;
    const item = pickedItem(element);
    if (item && matches(item.anchor, target)) return element;
  }
}

const flashTimers = new WeakMap<PickableElement, number>();
export function revealTarget(element: PickableElement) {
  element.scrollIntoView?.({ block: "center", inline: "nearest" });
  element.setAttribute("data-agent-reference", "");
  window.clearTimeout(flashTimers.get(element));
  flashTimers.set(element, window.setTimeout(() => element.removeAttribute("data-agent-reference"), 1_200));
}

/** Where an investment figure, breakdown or chart is shown: the holding's
 * page, the account's Performance tab or the Investments page's. */
function performancePath(target: { account_id?: string | null; symbol?: string | null; group?: string | null }) {
  const account = target.account_id ? "/accounts/" + encodeURIComponent(target.account_id) : null;
  if (account && target.symbol) return account + "/holdings/" + encodeURIComponent(target.symbol);
  if (account) return pathWith(account, { tab: "performance" });
  return pathWith("/investments", { tab: "performance" });
}

/** The Allocation tab of an account page, else of the Investments page. */
function allocationPath(target: { account_id?: string | null }) {
  const account = target.account_id ? "/accounts/" + encodeURIComponent(target.account_id) : "/investments";
  return pathWith(account, { tab: "allocation" });
}

/** The Tax tab of an account page, else of the Investments page, in the
 * picked year. */
function taxPath(target: { account_id?: string | null; year?: number | null }) {
  const account = target.account_id ? "/accounts/" + encodeURIComponent(target.account_id) : "/investments";
  return pathWith(account, { tab: "tax", ...(target.year ? { year: target.year } : {}) });
}

function pathWith(path: string, filters?: Record<string, unknown> | null) {
  const query = new URLSearchParams();
  for (const [key, value] of Object.entries(filters ?? {})) {
    for (const scalar of Array.isArray(value) ? value : [value]) {
      if (typeof scalar === "string" || typeof scalar === "number" || typeof scalar === "boolean") {
        query.append(key, String(scalar));
      }
    }
  }
  return query.size ? path + "?" + query.toString() : path;
}

export async function targetPath(target: Target, signal: AbortSignal, history = false): Promise<string> {
  if (target.kind === "transaction") {
    const id = "id" in target ? target.id : target.transaction_id;
    let account = "account_id" in target ? target.account_id : null;
    if (!account) {
      const { data, error } = await api.GET("/transactions/{tx_id}", { params: { path: { tx_id: id } }, signal });
      if (!data) throw new Error(errorDetail(error));
      account = data.postings.find((posting) => posting.account_path === data.account_path)?.account_id;
      if (!account) throw new Error("No register is available for this transaction.");
    }
    return pathWith("/accounts/" + encodeURIComponent(account), { transaction: id, ...(history ? { row_history: "1" } : {}) });
  }
  if ("id" in target) {
    const id = encodeURIComponent(target.id);
    switch (target.kind) {
      case "account": return "/accounts/" + id;
      case "budget": return pathWith("/budgets", { budget_id: target.id });
      case "schedule": return pathWith("/schedules", { schedule: target.id });
      case "category": return "/settings/categories#category-" + id;
      case "rule": return pathWith("/settings/rules", { rule: target.id });
      case "holding": return positionPath(target.id, signal);
      case "lot": {
        const { data, error } = await api.GET("/lots/{lot_id}", { params: { path: { lot_id: target.id } }, signal });
        if (!data) throw new Error(errorDetail(error));
        return positionPath(data.position_id, signal);
      }
    }
  }
  switch (target.kind) {
    case "account": return "/accounts/" + encodeURIComponent(target.account_id);
    case "budget_line": return pathWith("/budgets", { budget_id: target.budget_id, period: target.period });
    case "schedule_item": return pathWith("/schedules", { schedule: target.schedule_id, occurrence: target.occurrence_date });
    case "page":
      if (/^\/(?![\/\\])[^?#\\\x00-\x1F]*$/.test(target.route) || target.route === "/") {
        return pathWith(target.route, target.filters);
      }
      throw new Error("This saved page is unavailable.");
    case "figure":
    case "performance_breakdown":
      return performancePath(target);
    case "holding":
      return target.account_id ? holdingPage(target.account_id, target.symbol) : pathWith("/investments", target.group ? { group: target.group } : {});
    case "lot":
      return holdingPage(target.account_id, target.symbol);
    case "allocation":
      return allocationPath(target);
    case "tax_summary":
    case "sale":
      return taxPath(target);
    case "sell_estimate":
      return positionPath(target.position_id, signal);
    case "chart": {
      const range = typeof target.range === "string" ? target.range : undefined;
      switch (target.chart) {
        case "investment_performance": return performancePath(target);
        case "asset_mix": return allocationPath(target);
        case "balance_history": return pathWith("/accounts/" + encodeURIComponent(target.account_id ?? ""), { history: range });
        case "forecast": return pathWith("/accounts/" + encodeURIComponent(target.account_id ?? ""), { forecast: range });
        case "net_worth": return pathWith("/", { networth: range });
        case "spending": return pathWith("/spending", typeof target.range === "string" ? { period: target.range } : target.range);
        case "budget": return pathWith("/budgets", { budget_id: target.budget_id, period: range });
      }
    }
  }
}

export function anchorItem(anchor: Anchor) {
  return { anchor, label: anchor.label ?? anchor.kind.replace("_", " "), element: targetElement(anchor) };
}

export function referenceLabel(ref: components["schemas"]["ResolvedRef"]) {
  if (ref.kind !== "transaction") return ref.label;
  const element = targetElement(ref);
  const shown = element && pickedItem(element);
  return shown?.label.replace(/^Transaction · /, "") ?? ref.label;
}

const chipStyle = "max-w-full rounded-md bg-agent-soft px-2 py-1 text-left text-xs font-medium break-words text-agent hover:underline focus-visible:ring-2 focus-visible:ring-agent";

export function AgentChip({ target, label, history = false }: { target: Target; label: string; history?: boolean }) {
  const navigate = useNavigate();
  const ui = useAgentUi();
  const [error, setError] = useState<string>();
  const hovered = useRef<PickableElement | undefined>(undefined);
  const pending = useRef<AbortController | null>(null);
  const untint = () => {
    hovered.current?.removeAttribute("data-agent-reference-hover");
    hovered.current = undefined;
  };
  useEffect(() => () => { pending.current?.abort(); untint(); }, []);
  const tint = () => {
    untint();
    hovered.current = targetElement(target);
    hovered.current?.setAttribute("data-agent-reference-hover", "");
  };
  return (
    <>
      <button type="button" className={chipStyle} onMouseEnter={tint} onMouseLeave={untint} onFocus={tint} onBlur={untint} onClick={async () => {
        if (pending.current) return;
        setError(undefined);
        const element = !history && targetElement(target);
        if (element) {
          ui?.closePanelOnPhone();
          revealTarget(element);
          return;
        }
        const controller = new AbortController();
        pending.current = controller;
        try {
          const path = await targetPath(target, controller.signal, history);
          if (controller.signal.aborted) return;
          if (history) ui?.closePanel();
          else ui?.closePanelOnPhone();
          navigate(path, { state: history ? undefined : { agentTarget: target } });
        } catch (failure) {
          if (!controller.signal.aborted) setError(failure instanceof Error ? failure.message : "Could not open this item.");
        } finally {
          pending.current = null;
        }
      }}>{label}</button>
      {error && <span role="alert" className="text-xs text-destructive">{error}</span>}
    </>
  );
}

export function AnchorChips({ anchors }: { anchors: Anchor[] }) {
  return <div className="flex flex-wrap gap-1.5">
    {anchors.map((anchor, index) => {
      const item = anchorItem(anchor);
      return <AgentChip key={pickKey(item) + index} target={anchor} label={"About · " + item.label} />;
    })}
  </div>;
}
