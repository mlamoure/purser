/* Budgets page helpers (#706, DESIGN §3.8): periods, the lines table's tree,
 * the chart's geometry and the line batches an edit sends.
 *
 * Money stays decimal strings: every amount shown is one the server sent,
 * formatted through lib/money. Only the chart's pixel geometry goes through
 * plotCoordinate (lib/plot.ts), the one place a decimal string may become a
 * number. */

import type { components } from "../../api/schema";
import { moneySign } from "../../lib/money";
import { plotCoordinate } from "../../lib/plot";

export type BudgetOut = components["schemas"]["BudgetOut"];
export type BudgetDetail = components["schemas"]["BudgetDetailOut"];
export type BudgetLine = components["schemas"]["BudgetLineOut"];
export type BudgetLineVersion = components["schemas"]["BudgetLineVersionOut"];
export type BudgetLineIn = components["schemas"]["BudgetLineIn"];
export type BudgetStatus = components["schemas"]["BudgetStatusOut"];
export type BudgetChartOut = components["schemas"]["BudgetChartOut"];
export type BudgetChartBar = components["schemas"]["BudgetChartBarOut"];
export type StatusLine = components["schemas"]["BudgetStatusLineOut"];
export type SuggestOut = components["schemas"]["BudgetSuggestOut"];
export type SuggestionRow = components["schemas"]["BudgetSuggestionRowOut"];

export type Period = "monthly" | "yearly";

/* --------------------------------------------------------------------------
 * Periods
 * ------------------------------------------------------------------------ */

export const MONTH_NAMES = [
  "January",
  "February",
  "March",
  "April",
  "May",
  "June",
  "July",
  "August",
  "September",
  "October",
  "November",
  "December",
];

export const MONTH_SHORT = MONTH_NAMES.map((m) => m.slice(0, 3));

/** What the page is looking at: a month, or the year that month is in. */
export type ViewMode = "month" | "year";

/** "2026-11-17" or "2026-11" -> "2026-11". */
export const monthOf = (day: string) => day.slice(0, 7);

/** "2026-11" -> "November 2026"; a malformed value is returned as is. */
export function monthLabel(month: string): string {
  const m = /^(\d{4})-(\d{2})/.exec(month);
  const name = m ? MONTH_NAMES[Number(m[2]) - 1] : undefined;
  return m && name ? `${name} ${m[1]}` : month;
}

/** `months` months after (before, when negative) "YYYY-MM", by digits. */
export function addMonths(month: string, months: number): string {
  const [y, m] = month.split("-").map(Number);
  const index = y * 12 + (m - 1) + months;
  const year = Math.floor(index / 12);
  return `${String(year).padStart(4, "0")}-${String((index % 12) + 1).padStart(2, "0")}`;
}

/** The status route's `period`: "YYYY-MM" for a month, "YYYY" for a year. */
export const periodParam = (mode: ViewMode, month: string) => (mode === "year" ? month.slice(0, 4) : month);

/** The heading of a period: "November 2026" or "2026". */
export const periodLabel = (mode: ViewMode, month: string) =>
  mode === "year" ? month.slice(0, 4) : monthLabel(month);

export const PERIOD_LABELS: Record<Period, string> = { monthly: "Monthly", yearly: "Yearly" };

/* --------------------------------------------------------------------------
 * Words for amounts
 * ------------------------------------------------------------------------ */

/** A line's state in words, or null when there is nothing to say. Income
 * reads the other way round: more received than planned (`above_plan`) is
 * good news, never an overage. */
export function stateLabel(line: Pick<StatusLine, "state" | "kind">): { text: string; tone: "red" | "amber" | "green" } | null {
  if (line.state === "above_plan") return { text: "Above plan", tone: "green" };
  if (line.kind === "income") return null;
  if (line.state === "over") return { text: "Over", tone: "red" };
  if (line.state === "projected_over") return { text: "Projected over", tone: "amber" };
  return null;
}

/** A variance (budget less actual) as the word that goes with it: spending
 * under or over the budget, income below or above the plan. */
export function varianceWord(variance: string, kind: "expense" | "income"): string {
  const sign = moneySign(variance);
  if (sign === 0) return "on budget";
  if (kind === "income") return sign > 0 ? "below plan" : "above plan";
  return sign > 0 ? "under" : "over";
}

/* --------------------------------------------------------------------------
 * The lines table: rows in category-tree order
 * ------------------------------------------------------------------------ */

export type TableRow =
  /** A heading for top-most lines that share a parent category. */
  | { type: "group"; key: string; path: string }
  | { type: "line"; key: string; line: StatusLine; depth: number }
  /** A parent's remainder: its budget and actual less its sub-allocations'. */
  | { type: "rest"; key: string; line: StatusLine; depth: number };

const parentPath = (path: string) => path.split(".").slice(0, -1).join(".");

/** The status rows as the table shows them: each top-most line followed by
 * its sub-allocations (recursively) and then its "everything else" row; a
 * run of top-most lines under the same parent category (below the root)
 * gets that category as a heading, so the table reads like the category
 * tree. Order follows the category paths. */
export function treeRows(lines: StatusLine[]): TableRow[] {
  const byParent = new Map<string | null, StatusLine[]>();
  for (const line of [...lines].sort((a, b) => a.category.localeCompare(b.category))) {
    const list = byParent.get(line.parent) ?? [];
    list.push(line);
    byParent.set(line.parent, list);
  }
  const rows: TableRow[] = [];
  const walk = (line: StatusLine, depth: number) => {
    rows.push({ type: "line", key: line.category, line, depth });
    for (const child of byParent.get(line.category) ?? []) walk(child, depth + 1);
    if (line.everything_else) rows.push({ type: "rest", key: `${line.category}:rest`, line, depth: depth + 1 });
  };
  let group: string | null = null;
  for (const line of byParent.get(null) ?? []) {
    const parent = parentPath(line.category);
    // A line straight under a root ("expenses.housing") needs no heading.
    const heading = parent.includes(".") ? parent : null;
    if (heading && heading !== group) rows.push({ type: "group", key: `group:${heading}`, path: heading });
    group = heading;
    walk(line, heading ? 1 : 0);
  }
  return rows;
}

/* --------------------------------------------------------------------------
 * Chart geometry
 * ------------------------------------------------------------------------ */

/** The figures a chart bar is drawn from: a status line's, or the budget
 * chart read's bar (#1333), which carries the same fields. */
export type BarFigures = Pick<StatusLine, "budget" | "actual" | "scheduled_remaining" | "expected_to_date">;

export type ChartBar<L extends BarFigures = StatusLine> = {
  line: L;
  /** Pixel x where each part ends, from the bar's left edge. */
  track: number;
  actual: number;
  scheduledEnd: number;
  /** The period's elapsed share, as a pixel x; null when not paced. */
  tick: number | null;
};

/** Where the bars' parts end, in pixels of `width`. A bar's track is its
 * budget; every bar shares one scale *relative to its own budget*, so the
 * elapsed-share tick lines up across bars of the same period and spending
 * well over budget shows as a fill past the track's end. The scale reaches
 * the largest (actual + scheduled) / budget among the bars, at least 1 and at
 * most 1.5; anything beyond runs to the edge. */
export function chartBars<L extends BarFigures>(lines: L[], width: number): ChartBar<L>[] {
  const share = (part: string | null | undefined, whole: string): number => {
    const w = plotCoordinate(whole);
    const p = plotCoordinate(part);
    if (w <= 0) return p > 0 ? Infinity : 0;
    return Math.max(0, p / w);
  };
  const reach = (line: L) =>
    share(line.actual, line.budget) + (line.scheduled_remaining ? share(line.scheduled_remaining, line.budget) : 0);
  const scale = Math.min(1.5, Math.max(1, ...lines.map(reach)));
  const x = (fraction: number) => (Math.min(fraction, scale) / scale) * width;
  return lines.map((line) => {
    const actual = share(line.actual, line.budget);
    const scheduled = line.scheduled_remaining ? share(line.scheduled_remaining, line.budget) : 0;
    const tick =
      line.expected_to_date != null && moneySign(line.budget) > 0 ? x(share(line.expected_to_date, line.budget)) : null;
    return {
      line,
      track: moneySign(line.budget) > 0 ? x(1) : 0,
      actual: x(actual),
      scheduledEnd: x(actual + scheduled),
      tick,
    };
  });
}

/* --------------------------------------------------------------------------
 * Line batches
 * ------------------------------------------------------------------------ */

/** Where an edit applies from: the period on screen ("current": the current
 * ledger month, the server's default, or the month or year being viewed; see
 * `applyDate`), so earlier months keep their budget, or the budget's start. */
export type ApplyFrom = "current" | "start";

/** The first date a line of `period` can carry in a budget starting on
 * `startsOn`: the start itself, or January 1 of its year for a yearly line. */
export const firstDate = (period: Period, startsOn: string) =>
  period === "yearly" ? `${startsOn.slice(0, 4)}-01-01` : startsOn;

/** Whether the page shows the current period (this month, or this year in
 * Year mode). */
export const isCurrentPeriod = (mode: ViewMode, month: string, ledgerMonth: string) =>
  mode === "year" ? month.slice(0, 4) === ledgerMonth.slice(0, 4) : month === ledgerMonth;

const later = (a: string, b: string) => (a > b ? a : b);

/** The date an edit made on screen takes effect from, or null when the page
 * shows the current period (the server's default then: this month, January 1
 * of this year for a yearly line).
 *
 * Viewing another month: a monthly line from that month, a yearly line from
 * January 1 of its year. Viewing another year: January 1 of it (a monthly
 * line from the budget's start when that is later). Never before the
 * budget's start (its year for a yearly line). */
export function applyDate(
  period: Period,
  mode: ViewMode,
  month: string,
  ledgerMonth: string,
  startsOn: string,
): string | null {
  if (isCurrentPeriod(mode, month, ledgerMonth)) return null;
  const year = month.slice(0, 4);
  if (period === "yearly") return later(`${year}-01-01`, firstDate("yearly", startsOn));
  const first = mode === "year" ? `${year}-01-01` : `${month}-01`;
  return later(first, startsOn);
}

/** Where "Changes apply from" points in words: "this month", or the month
 * an edit to a monthly line on screen would start ("September 2026"). */
export function applyLabel(mode: ViewMode, month: string, ledgerMonth: string, startsOn: string): string {
  const day = applyDate("monthly", mode, month, ledgerMonth, startsOn);
  return day ? monthLabel(day) : "this month";
}

/** The version of `line` in effect on `day` (its versions need
 * `history=true`), or null before its first one. */
export function versionOn(line: BudgetLine, day: string): BudgetLineVersion | null {
  const versions = [...(line.versions ?? [line])].sort((a, b) => a.effective_from.localeCompare(b.effective_from));
  let found: BudgetLineVersion | null = null;
  for (const v of versions) {
    if (v.effective_from > day) break;
    found = v;
  }
  return found;
}

/** The batch entries that set a line's amount (and seasonal amounts).
 *
 * - From the period on screen: one entry, dated `from` (see `applyDate`), or
 *   undated for the current period, which the server dates this month (this
 *   year for a yearly line).
 * - From the budget's start: every version up to the one in effect now, in
 *   the run of versions with the current period, gets the new amount, and a
 *   line that began after the budget started gets a version on the start
 *   too. Ended versions stay ended; dated future changes stay as they are.
 *
 * `monthAmounts` undefined leaves `month_amounts` out, so the server keeps
 * each version's seasonal amounts; null clears them (sent as null); an array
 * sets them. */
export function amountEntries(
  line: BudgetLine,
  startsOn: string,
  applyFrom: ApplyFrom,
  amount: string,
  monthAmounts?: (string | null)[] | null,
  from?: string | null,
): BudgetLineIn[] {
  const period = line.period as Period;
  const seasonal = () => {
    if (period !== "monthly" || monthAmounts === undefined) return {};
    return { month_amounts: monthAmounts };
  };
  if (applyFrom === "current") {
    return [{ category: line.category, amount, remove: false, ...(from ? { effective_from: from } : {}), ...seasonal() }];
  }
  const versions = [...(line.versions ?? [line])].sort((a, b) => a.effective_from.localeCompare(b.effective_from));
  const upTo = versions.filter((v) => v.effective_from <= line.effective_from);
  let runStart = upTo.length - 1;
  while (runStart > 0 && upTo[runStart - 1].period === period) runStart--;
  const run = upTo.slice(runStart).filter((v) => v.amount != null);
  const entries: BudgetLineIn[] = run.map((v) => ({
    category: line.category,
    period,
    amount,
    effective_from: v.effective_from,
    remove: false,
    ...seasonal(),
  }));
  const start = firstDate(period, startsOn);
  if (runStart === 0 && (run[0]?.effective_from ?? line.effective_from) > start) {
    entries.unshift({
      category: line.category,
      period,
      amount,
      effective_from: start,
      remove: false,
      ...seasonal(),
      // A new first version has nothing to keep: it starts with the
      // seasonal amounts of the version after it.
      ...(period === "monthly" && monthAmounts === undefined && (run[0]?.month_amounts ?? line.month_amounts)
        ? { month_amounts: run[0]?.month_amounts ?? line.month_amounts }
        : {}),
    });
  }
  return entries;
}

/** A refusal naming a batch line ("line 1 (expenses.dining): ...") with the
 * category's name instead of its path. */
export function lineErrorText(detail: string, name: (path: string) => string): string {
  const m = /^line \d+ \(([^)]+)\): (.*)$/s.exec(detail);
  return m ? `${name(m[1])}: ${m[2]}` : detail;
}

/** The basis of a suggested amount, in words. */
export const BASIS_LABELS: Record<string, string> = {
  median_month: "a typical month",
  scheduled_monthly_equivalent: "scheduled bills",
  trailing_12_months: "the last 12 months",
};

/** A basis in words, including "annualized_from_6_months". */
export function basisLabel(basis: string): string {
  const m = /^annualized_from_(\d+)_months$/.exec(basis);
  if (m) return `${m[1]} month${m[1] === "1" ? "" : "s"}, as a year`;
  return BASIS_LABELS[basis] ?? basis;
}
