/* Budget widget view (#706): one bar row per line, budget against actual.
 * The track is the budget, the fill the actual (the destructive colour when
 * over), a lighter segment after it the scheduled bills still to come, and a
 * tick at the period's elapsed share, where spending on pace would be. The
 * header carries the expense totals the headline speaks. The inline rows
 * are compact (#706 polish round) but carry every field the bars draw; when
 * the answer left rows out, the complete table behind status_uri is read in
 * the background and redrawn (a progressive enhancement, like the other
 * widgets' underlays: a host without resource support keeps the inline rows
 * and the "Show all lines" button). Reads only: the month stepper re-calls
 * budget_status — no mutation (guardrail 11). Themed
 * through theme.css variables alone (guardrail 9). Kept apart from main.ts
 * so it renders in vitest without booting a host. */

import type { BudgetStatusLine, BudgetStatusResult } from "../lib/contracts";
import type { WidgetHost } from "../lib/host";
import { clear, h, money, moneySign, negateMoney, num, pathLabel } from "../lib/kit";

const MONTHS = [
  "January", "February", "March", "April", "May", "June",
  "July", "August", "September", "October", "November", "December",
];

function periodLabel(data: BudgetStatusResult): string {
  if (data.view === "month" && data.period) {
    const [y, m] = data.period.split("-").map((v) => parseInt(v, 10));
    return `${MONTHS[(m ?? 1) - 1]} ${y}`;
  }
  if (data.view === "year" && data.period) return data.period;
  return `${data.start} to ${data.end}`;
}

export function stepMonth(period: string, delta: number): string {
  const [y, m] = period.split("-").map((v) => parseInt(v, 10));
  const total = y * 12 + (m - 1) + delta;
  return `${Math.floor(total / 12)}-${String((total % 12) + 1).padStart(2, "0")}`;
}

function days(a: string, b: string): number {
  return Math.round((Date.parse(b) - Date.parse(a)) / 86_400_000) + 1;
}

/** Share of [start, end] elapsed on the ledger day (today included), or
 * null outside the window: only a period holding today has a pace tick. */
export function elapsedShare(start: string, end: string, today: string): number | null {
  if (today < start || today > end) return null;
  return days(start, today) / days(start, end);
}

function yearWindow(day: string): [string, string] {
  const year = day.slice(0, 4);
  return [`${year}-01-01`, `${year}-12-31`];
}

/** The tick's position for a group: a monthly line in the month view paces
 * on the month, a yearly line on its year; a year view on the year. A
 * prorated range has no pacing. */
function groupShare(data: BudgetStatusResult, yearly: boolean): number | null {
  if (!data.paced || data.view === "range") return null;
  if (yearly && data.view === "month") return elapsedShare(...yearWindow(data.start), data.ledger_day);
  return elapsedShare(data.start, data.end, data.ledger_day);
}

const STATE_TEXT: Record<string, string> = {
  over: "over",
  projected_over: "projected over",
  above_plan: "above plan",
};

export function lineRow(line: BudgetStatusLine, share: number | null): HTMLElement {
  const actual = num(line.actual);
  const scheduled = line.scheduled_remaining ? num(line.scheduled_remaining) : 0;
  const budget = line.budget !== undefined ? num(line.budget) : null;
  const domain = Math.max(budget ?? 0, actual + Math.max(scheduled, 0), 1);
  // Pixel layout only: two decimals of a percentage, never an amount.
  const pct = (v: number) => `${Math.round(Math.max(0, Math.min(100, (v / domain) * 100)) * 100) / 100}%`;
  const income = line.kind === "income";
  // Only spending goes over: income above plan is never the danger colour.
  const over = line.state === "over" && !income;
  const projected = line.state === "projected_over";
  const fill = over ? "var(--text-danger)" : "var(--text-accent)";

  const badge = STATE_TEXT[line.state]
    ? h(
        "span",
        {
          class: `badge ${over ? "badge-danger" : line.state === "above_plan" ? "badge-success" : "badge-warning"}`,
          "data-state": line.state,
        },
        STATE_TEXT[line.state],
      )
    : null;
  const figures =
    budget !== null
      ? `${money(line.actual)} of ${money(line.budget)}`
      : `${money(line.actual)} (budget withheld)`;

  const bar = h(
    "div",
    {
      class: "budget-bar",
      role: "img",
      "aria-label": `${pathLabel(line.category)}: ${figures}${badge ? `, ${STATE_TEXT[line.state]}` : ""}`,
      style: "position:relative;height:10px;margin-top:4px;",
    },
    budget !== null
      ? h("div", {
          class: "budget-track",
          style: `position:absolute;left:0;top:0;height:10px;border-radius:5px;background:var(--surface-1);border:0.5px solid var(--border);width:${pct(budget)};`,
        })
      : null,
    h("div", {
      class: "budget-fill",
      style: `position:absolute;left:0;top:0;height:10px;border-radius:5px;background:${fill};width:${pct(actual)};`,
    }),
    scheduled > 0
      ? h("div", {
          class: "budget-scheduled",
          style: `position:absolute;top:0;height:10px;border-radius:0 5px 5px 0;background:${projected ? "var(--text-warning)" : fill};opacity:${projected ? "0.6" : "0.35"};left:${pct(actual)};width:${pct(scheduled)};`,
        })
      : null,
    budget !== null && budget > 0 && actual + Math.max(scheduled, 0) > budget
      ? h("div", {
          class: "budget-end",
          style: `position:absolute;top:-2px;height:14px;width:1.5px;background:var(--text-secondary);left:${pct(budget)};`,
        })
      : null,
    share !== null && budget !== null
      ? h("div", {
          class: "budget-tick",
          style: `position:absolute;top:-3px;height:16px;width:2px;background:var(--text-primary);left:${pct(budget * share)};`,
        })
      : null,
  );

  const detail: string[] = [];
  if (line.carved_from) detail.push(`apart from ${pathLabel(line.carved_from)}`);
  if (line.covered_from) detail.push(`counts from ${line.covered_from}`);
  if (scheduled > 0) detail.push(`${money(line.scheduled_remaining)} scheduled`);
  if (line.left !== undefined) {
    detail.push(moneySign(line.left) >= 0 ? `${money(line.left)} left` : `${money(negateMoney(line.left))} over`);
  }

  return h(
    "div",
    { class: "budget-line", "data-category": line.category, style: `margin-bottom:14px;${line.parent ? "padding-left:16px;" : ""}` },
    h(
      "div",
      { style: "display:flex;justify-content:space-between;gap:8px;font-size:13px;align-items:baseline;" },
      h(
        "span",
        { style: "font-weight:500;display:flex;gap:6px;align-items:baseline;" },
        pathLabel(line.category),
        income ? h("span", { style: "font-size:12px;color:var(--text-muted);font-weight:400;" }, "income") : null,
        badge,
      ),
      h("span", { style: "color:var(--text-secondary);white-space:nowrap;" }, figures),
    ),
    bar,
    detail.length
      ? h("p", { style: "font-size:12px;color:var(--text-muted);margin:3px 0 0;" }, detail.join(" · "))
      : null,
  );
}

function section(title: string, lines: BudgetStatusLine[], share: number | null): HTMLElement | null {
  if (!lines.length) return null;
  return h(
    "div",
    { style: "margin-top:14px;" },
    h("p", { style: "font-size:12px;color:var(--text-muted);margin:0 0 8px;text-transform:uppercase;letter-spacing:0.04em;" }, title),
    ...lines.map((line) => lineRow(line, share)),
  );
}

function summary(data: BudgetStatusResult): string {
  const e = data.totals.expense;
  const parts = [`${money(e.actual)} of ${money(e.budget)} spent`];
  if (e.scheduled_remaining && moneySign(e.scheduled_remaining) !== 0) {
    parts.push(`${money(e.scheduled_remaining)} in scheduled bills to come`);
  }
  if (moneySign(e.left) >= 0) {
    parts.push(e.per_day && e.days_remaining ? `${money(e.left)} left (${money(e.per_day, { cents: true })} a day)` : `${money(e.left)} left`);
  } else {
    parts.push(`${money(negateMoney(e.left))} over`);
  }
  return parts.join(" · ");
}

function swatch(style: string): HTMLElement {
  return h("span", { "aria-hidden": "true", style: `display:inline-block;vertical-align:middle;margin-right:4px;${style}` });
}

/** What the marks mean: the pace tick, scheduled bills, projected over (the
 * warning colour), over (the danger colour) and the line where the budget
 * ends on a bar that runs past it. Only the marks the card draws. */
export function legend(data: BudgetStatusResult): HTMLElement {
  const lines = [...data.lines, ...data.yearly_lines];
  const items: HTMLElement[] = [];
  const item = (mark: HTMLElement, text: string) =>
    items.push(h("span", { style: "white-space:nowrap;" }, mark, text));
  if (groupShare(data, false) !== null || groupShare(data, true) !== null) {
    item(swatch("width:2px;height:12px;background:var(--text-primary);"), "where spending on pace would be");
  }
  if (lines.some((l) => l.scheduled_remaining && moneySign(l.scheduled_remaining) > 0 && l.state !== "projected_over")) {
    item(swatch("width:14px;height:8px;border-radius:3px;background:var(--text-accent);opacity:0.35;"), "scheduled to come");
  }
  if (lines.some((l) => l.state === "projected_over")) {
    item(swatch("width:14px;height:8px;border-radius:3px;background:var(--text-warning);opacity:0.6;"), "projected over");
  }
  if (lines.some((l) => l.state === "over" && l.kind !== "income")) {
    item(swatch("width:14px;height:8px;border-radius:3px;background:var(--text-danger);"), "over budget");
  }
  if (
    lines.some((l) => {
      if (l.budget === undefined) return false;
      const b = num(l.budget);
      const reach = num(l.actual) + (l.scheduled_remaining ? Math.max(num(l.scheduled_remaining), 0) : 0);
      return b > 0 && reach > b;
    })
  ) {
    item(swatch("width:1.5px;height:12px;background:var(--text-secondary);"), "where the budget ends");
  }
  return h(
    "p",
    { class: "budget-legend", style: "font-size:12px;color:var(--text-muted);margin:8px 0 0;display:flex;flex-wrap:wrap;gap:4px 12px;" },
    ...items,
  );
}

export function render(data: BudgetStatusResult, host: WidgetHost, complete = false): void {
  const root = document.getElementById("root");
  if (!root) return;
  clear(root);

  async function recall(period: string): Promise<void> {
    const next = await host.callTool<BudgetStatusResult>("budget_status", {
      budget: data.budget.id,
      period,
      ...(data.category ? { category: data.category } : {}),
    });
    if (next) {
      render(next, host);
      host.tellModel(`Viewing the ${period} budget: ${summary(next)}.`);
    }
  }

  async function showAll(): Promise<void> {
    const body = await host.readResource(data.status_uri);
    if (!body) return;
    let full: BudgetStatusResult;
    try {
      full = JSON.parse(body) as BudgetStatusResult;
    } catch {
      return;
    }
    if (!Array.isArray(full.lines) || !Array.isArray(full.yearly_lines)) return;
    render({ ...data, lines: full.lines, yearly_lines: full.yearly_lines, truncated: false }, host, true);
  }

  const name = data.budget.name ?? "Budget";
  const header = h(
    "div",
    { style: "display:flex;align-items:flex-start;justify-content:space-between;gap:12px;" },
    h(
      "div",
      {},
      h(
        "p",
        { style: "font-size:13px;color:var(--text-secondary);margin:0;display:flex;gap:6px;align-items:center;" },
        `${name} · ${periodLabel(data)}${data.prorated ? " (prorated)" : ""}${
          data.budget.starts_on ? ` · counts from ${data.budget.starts_on}` : ""
        }`,
        data.budget.is_active ? h("span", { class: "badge badge-success" }, "Active") : h("span", { class: "badge badge-warning" }, "Scenario"),
      ),
      h("p", { class: "budget-summary", style: "font-size:15px;font-weight:500;margin:4px 0 0;" }, summary(data)),
    ),
    data.view === "month" && data.period
      ? h(
          "div",
          { style: "display:flex;gap:4px;align-items:center;" },
          h("button", { class: "pill", "aria-label": "Previous month", onclick: () => void recall(stepMonth(data.period ?? "", -1)) }, "‹"),
          h("button", { class: "pill", "aria-label": "Next month", onclick: () => void recall(stepMonth(data.period ?? "", 1)) }, "›"),
        )
      : null,
  );

  const card = h(
    "div",
    { class: "card" },
    header,
    section(data.view === "month" ? "Monthly" : "Lines", data.lines, groupShare(data, false)),
    section("Yearly · year to date", data.yearly_lines, groupShare(data, true)),
  );
  if (!data.lines.length && !data.yearly_lines.length) {
    card.append(h("p", { style: "font-size:13px;color:var(--text-muted);margin:12px 0 0;" }, "No lines in this budget for the period."));
  }
  const notes: string[] = [];
  if (moneySign(data.unbudgeted.total) !== 0) {
    const n = data.unbudgeted.category_count;
    notes.push(`Unbudgeted spending ${money(data.unbudgeted.total)} in ${n} ${n === 1 ? "category" : "categories"}.`);
  }
  if (data.covering_line) {
    const c = data.covering_line;
    notes.push(
      `Inside the ${pathLabel(c.category)} line: ${money(c.actual)} here, ${money(c.line_actual)}${
        c.budget !== undefined ? ` of ${money(c.budget)}` : ""
      } for the whole line.`,
    );
  }
  for (const note of notes) {
    card.append(h("p", { style: "font-size:12px;color:var(--text-muted);margin:8px 0 0;" }, note));
  }
  card.append(legend(data));
  if (data.truncated) {
    const shown = data.lines.length + data.yearly_lines.length;
    card.append(
      h(
        "p",
        { style: "font-size:12px;color:var(--text-muted);margin:8px 0 0;display:flex;gap:8px;align-items:center;" },
        `Showing ${shown} of ${data.counts.lines} lines — totals cover everything.`,
        h("button", { class: "pill", onclick: () => void showAll() }, "Show all lines"),
      ),
    );
  }
  root.append(card);
  // Rows left out inline: fetch the complete table, never needed for first paint.
  if (data.truncated && !complete) void showAll();
}
