/* Digest widget view (issue #77): the compact receipt behind the agent's
 * morning brief — one icon line per material item, the active budget's
 * over-budget lines among them (#706). Kept apart from main.ts so it renders
 * in vitest without booting a host. Themed through theme.css variables
 * alone (guardrail 9). */

import type { WidgetHost } from "../lib/host";
import { clear, h, icon, money, moneySign, pathLabel, shortDate } from "../lib/kit";

/** One active-budget line that went over or is projected to (#706). */
export interface DigestBudgetLine {
  category: string;
  period: string;
  level: "over" | "projected_over";
  budget: string;
  actual: string;
  scheduled_remaining: string;
  overage: string;
  budget_id: string;
}

export interface WhatsNewResult {
  cursor: string | null;
  transactions: {
    count: number;
    total: string;
    notable: { payee: string | null; description?: string | null; amount?: string; transaction_id: string }[];
    truncated: boolean;
  };
  matches: { name: string; amount: string; variance: string; match_id: string }[];
  matches_truncated: boolean;
  price_changes: { payee: string; delta: string; schedule_id: string }[];
  price_changes_truncated: boolean;
  forecast_flags: { account: string; low: string | null; date: string }[];
  upcoming: {
    count: number;
    total: string;
    items: { date: string; name: string; amount: string; transaction_id: string }[];
    truncated: boolean;
  };
  sync: { failures: number };
  /** Optional: an older server sends no budget section. */
  budget?: { count: number; lines: DigestBudgetLine[]; truncated: boolean };
  events_truncated: boolean;
}

function line(
  glyph: Parameters<typeof icon>[0],
  color: string,
  content: (Node | string)[],
  onclick?: () => void,
): HTMLElement {
  return h(
    "div",
    {
      style:
        "display:flex;gap:10px;align-items:flex-start;margin-bottom:10px;" +
        (onclick ? "cursor:pointer;" : ""),
      ...(onclick ? { onclick } : {}),
    },
    h("span", { style: "margin-top:1px;flex:none;" }, icon(glyph, color, 17)),
    h("span", { style: "font-size:14px;" }, ...content),
  );
}

export function render(data: WhatsNewResult, host: WidgetHost): void {
  const root = document.getElementById("root");
  if (!root) return;
  clear(root);

  const lines: HTMLElement[] = [];
  const tx = data.transactions;
  if (tx.count) {
    const names = tx.notable
      .map((n) => n.payee ?? n.description ?? "?")
      .slice(0, 2)
      .join(", ");
    lines.push(
      line("receipt", "var(--text-secondary)", [
        `${tx.count} new transaction${tx.count === 1 ? "" : "s"} · ${money(tx.total)} `,
        names
          ? h("span", { style: "color:var(--text-muted);font-size:13px;" }, `(${names})`)
          : "",
      ]),
    );
  }
  for (const match of data.matches) {
    const clean = moneySign(match.variance) === 0;
    lines.push(
      line(clean ? "check" : "alert", `var(--text-${clean ? "success" : "warning"})`, [
        `${match.name} matched · ${money(match.amount)}${clean ? ", variance $0" : `, variance ${money(match.variance, { sign: true, cents: true })}`}`,
      ]),
    );
  }
  for (const change of data.price_changes) {
    lines.push(
      line("arrow-up", "var(--text-danger)", [
        `${change.payee} price change · ${money(change.delta, { sign: true, cents: true })}/mo`,
      ]),
    );
  }
  for (const flag of data.forecast_flags) {
    const leaf = flag.account.split(".").at(-1) ?? flag.account;
    lines.push(
      line("alert", "var(--text-warning)", [
        `${leaf.charAt(0).toUpperCase()}${leaf.slice(1)} projected${flag.low ? ` at ${money(flag.low)}` : " short"} on ${shortDate(flag.date)}`,
      ]),
    );
  }
  const budget = data.budget;
  if (budget?.count) {
    for (const item of budget.lines) {
      const over = item.level === "over";
      lines.push(
        line(over ? "alert" : "clock", `var(--text-${over ? "danger" : "warning"})`, [
          `${pathLabel(item.category)} ${over ? "over budget" : "projected over budget"} · ` +
            `${money(item.overage, { cents: true })} over ${money(item.budget, { cents: true })} for ${item.period}`,
        ]),
      );
      lines[lines.length - 1].dataset.budget = item.category;
    }
    const more = budget.count - budget.lines.length;
    if (more > 0) {
      lines.push(
        line("alert", "var(--text-muted)", [
          `${more} more budget line${more === 1 ? "" : "s"} over or projected over`,
        ]),
      );
    }
  }
  if (data.upcoming.count) {
    lines.push(
      line("clock", "var(--text-secondary)", [
        `This week: ${data.upcoming.count} bill${data.upcoming.count === 1 ? "" : "s"} expected · ${money(data.upcoming.total)}`,
      ]),
    );
  }
  if (data.sync.failures) {
    lines.push(line("alert", "var(--text-danger)", [`${data.sync.failures} sync failure(s)`]));
  }
  if (lines.length === 0) {
    lines.push(line("check", "var(--text-success)", ["Quiet since your last check."]));
  }
  lines[lines.length - 1].style.marginBottom = "0";

  root.append(
    h(
      "div",
      { class: "card", style: "max-width:520px;" },
      h(
        "p",
        { style: "font-size:13px;color:var(--text-secondary);margin:0 0 12px;" },
        `What's new · ${new Date().toLocaleDateString("en-US", { month: "short", day: "numeric" })}`,
      ),
      ...lines,
    ),
  );
  void host;
}

