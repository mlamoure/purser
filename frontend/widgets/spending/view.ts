/* Spending widget (issue #76): bar rows against the user's own baseline —
 * bar = current amount, tick = baseline, delta chips red/green, biggest-
 * mover footnote with payee attribution. Bar click drills the ltree subtree
 * through the same tool; the month stepper walks adjacent periods. Classic
 * (non-baseline) payloads render as plain bars. Kept apart from main.ts so
 * it renders in vitest without booting a host. */

import type { SpendingBaselineResult, SpendingClassicResult, SpendingResult } from "../lib/contracts";
import type { WidgetHost } from "../lib/host";
import { CHART, clear, compareMoney, h, icon, money, moneySign, negateMoney, num, sumMoney } from "../lib/kit";

function isBaseline(data: SpendingResult): data is SpendingBaselineResult {
  return "baseline_total" in data;
}

function label(key: string): string {
  const leaf = key.split(".").at(-1) ?? key;
  return leaf.charAt(0).toUpperCase() + leaf.slice(1).replace(/_/g, " ");
}

/** A group's name: a category's key is its path; a payee, a month and a tag
 * (#1728) are their own names, shown as they are. */
function groupName(groupBy: string, key: string): string {
  return groupBy === "category" ? label(key) : key;
}

function monthLabel(period: string): string {
  const [y, m] = period.split("-").map((v) => parseInt(v, 10));
  return `${["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"][(m ?? 1) - 1]} ${y}`;
}

function stepMonth(period: string, delta: number): string {
  const [y, m] = period.split("-").map((v) => parseInt(v, 10));
  const total = y * 12 + (m - 1) + delta;
  return `${Math.floor(total / 12)}-${String((total % 12) + 1).padStart(2, "0")}`;
}

/** An amount without its sign, as a decimal string. */
function magnitude(dec: string): string {
  return moneySign(dec) < 0 ? negateMoney(dec) : dec;
}

function renderBaseline(data: SpendingBaselineResult, host: WidgetHost): void {
  const root = document.getElementById("root");
  if (!root) return;
  clear(root);

  const delta = sumMoney([data.grand_total, negateMoney(data.baseline_total)]);
  const over = moneySign(delta) >= 0;
  const maxAmount = Math.max(...data.rows.map((r) => Math.max(num(r.amount), num(r.baseline))), 1);

  const drill = data.group_by === "payee";
  const header = h(
    "div",
    { style: "display:flex;align-items:baseline;justify-content:space-between;margin-bottom:16px;" },
    h(
      "div",
      {},
      h(
        "p",
        { style: "font-size:13px;color:var(--text-secondary);margin:0;" },
        `${monthLabel(data.period)} spending${drill ? " — by payee" : ""}`,
      ),
      h(
        "p",
        { style: "font-size:24px;font-weight:500;margin:0;" },
        money(data.grand_total),
        " ",
        h(
          "span",
          { style: `font-size:13px;font-weight:400;color:var(--text-${over ? "danger" : "success"});` },
          `${money(delta, { sign: true })} vs ${data.baseline.replace(/_/g, " ").replace("avg", "").trim() || "baseline"} avg`,
        ),
      ),
    ),
    h(
      "div",
      { style: "display:flex;gap:4px;align-items:center;" },
      h("button", { class: "pill", onclick: () => void recall(stepMonth(data.period, -1)) }, "‹"),
      h("span", { style: "font-size:12px;color:var(--text-muted);" }, "tick = baseline"),
      h("button", { class: "pill", onclick: () => void recall(stepMonth(data.period, 1)) }, "›"),
    ),
  );

  async function recall(period: string, category?: string, groupBy?: string): Promise<void> {
    const next = await host.callTool<SpendingResult>("spending_summary", {
      ...data.filter,
      period,
      baseline: data.baseline,
      group_by: groupBy ?? data.group_by,
      ...(category ? { category } : {}),
    });
    if (next && isBaseline(next)) {
      renderBaseline(next, host);
      host.tellModel(`Viewing ${period} spending vs ${data.baseline}: ${money(next.grand_total)}.`);
    }
  }

  const rows = data.rows.map((row) => {
    const width = (num(row.amount) / maxAmount) * 100;
    const tick = (num(row.baseline) / maxAmount) * 100;
    const rowSign = moneySign(row.delta);
    return h(
      "div",
      { style: "margin-bottom:14px;" },
      h(
        "div",
        { style: "display:flex;justify-content:space-between;font-size:13px;margin-bottom:4px;" },
        h("span", { style: "font-weight:500;" }, groupName(data.group_by, row.key)),
        h(
          "span",
          { style: "color:var(--text-secondary);" },
          money(row.amount),
          " ",
          h(
            "span",
            { style: `color:var(--text-${rowSign > 0 ? "danger" : "success"});` },
            rowSign === 0 ? "" : money(row.delta, { sign: true }),
          ),
        ),
      ),
      h(
        "div",
        {
          style:
            "position:relative;height:10px;background:var(--surface-1);border-radius:5px;" +
            (drill ? "" : "cursor:pointer;"),
          onclick: () => {
            if (!drill) void recall(data.period, row.key, "payee");
          },
        },
        h("div", {
          style: `position:absolute;left:0;top:0;height:10px;border-radius:5px;background:${CHART.bar};width:${Math.max(2, width)}%;`,
        }),
        h("div", {
          style: `position:absolute;top:-3px;height:16px;width:2px;background:var(--text-muted);left:${Math.min(99, tick)}%;`,
        }),
      ),
    );
  });

  const card = h("div", { class: "card" }, header, ...rows);

  const moverRow = [...data.rows]
    .filter((r) => r.top_payee_mover)
    .sort((a, b) => compareMoney(magnitude(b.delta), magnitude(a.delta)))[0];
  if (moverRow?.top_payee_mover) {
    const mover = moverRow.top_payee_mover;
    card.append(
      h(
        "p",
        { style: "font-size:13px;color:var(--text-secondary);margin:14px 0 0;display:flex;align-items:center;gap:6px;" },
        icon("trend-up", "currentColor", 15),
        `Biggest mover: ${label(moverRow.key).toLowerCase()} ${money(moverRow.delta, { sign: true })}, mostly ${mover.payee} (${mover.count} orders vs your usual ${mover.baseline_count})`,
      ),
    );
  }
  if (data.truncated) {
    card.append(
      h("p", { style: "font-size:12px;color:var(--text-muted);margin:8px 0 0;" }, "Showing the largest categories — totals cover everything."),
    );
  }
  root.append(card);
}

function renderClassic(data: SpendingClassicResult, host: WidgetHost): void {
  const root = document.getElementById("root");
  if (!root) return;
  clear(root);
  const rows = data.rows.map((row) => ({ name: groupName(data.group_by, row.key), total: row.total ?? "0" }));
  // By tag, what has none is in no row (#1728).
  if (data.no_tag && moneySign(data.no_tag.total) !== 0) rows.push({ name: "No tag", total: data.no_tag.total });
  const maxTotal = Math.max(...rows.map((r) => Math.abs(num(r.total))), 1);
  root.append(
    h(
      "div",
      { class: "card" },
      h(
        "p",
        { style: "font-size:13px;color:var(--text-secondary);margin:0 0 4px;" },
        `Spending by ${data.group_by}${data.filter.tag ? ` · ${data.filter.tag}` : ""}`,
      ),
      h("p", { style: "font-size:24px;font-weight:500;margin:0 0 12px;" }, money(data.grand_total ?? "0")),
      ...rows.map((row) =>
        h(
          "div",
          { style: "margin-bottom:12px;" },
          h(
            "div",
            { style: "display:flex;justify-content:space-between;font-size:13px;margin-bottom:4px;" },
            h("span", { style: "font-weight:500;" }, row.name),
            h("span", { style: "color:var(--text-secondary);" }, money(row.total)),
          ),
          h(
            "div",
            { style: "position:relative;height:10px;background:var(--surface-1);border-radius:5px;" },
            h("div", {
              style: `position:absolute;left:0;top:0;height:10px;border-radius:5px;background:${CHART.bar};width:${Math.max(2, (Math.abs(num(row.total)) / maxTotal) * 100)}%;`,
            }),
          ),
        ),
      ),
    ),
  );
  void host;
}

export function render(data: SpendingResult, host: WidgetHost): void {
  if (isBaseline(data)) renderBaseline(data, host);
  else renderClassic(data, host);
}
