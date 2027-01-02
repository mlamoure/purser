/* A split row named by what it is (#1080): its main line and the count of
 * the others ("Salary & wages +6"), with every line listed for screen
 * readers, and on hover a card grouping the lines (#1114, decision 210). The
 * list response carries the lines (`split_brief`, largest first, in the
 * row's own sign, each account line saying whether it is `unbacked`). */

import type { components } from "../api/schema";
import { absMoney, compareMoney, formatMoney, moneySign, percentOf, sumMoney } from "./money";
import type { PathName } from "./names";
import type { TagBrief } from "./tags";

type TransactionOut = components["schemas"]["TransactionOut"];
export type SplitBriefLine = components["schemas"]["SplitBriefLine"];
export type SplitPresentationLine = SplitBriefLine & {
  confirmation?: "Cleared" | "Waiting" | "Not tracked";
};

/** A line's name: a category's name, or "To <account>" for an account line
 * the money leaves the row for ("From <account>" for one it comes from). */
export function splitLineName(line: SplitBriefLine, name: PathName): string {
  const account = /^\[(.*)\]$/.exec(line.target);
  if (!account) return name(line.target);
  return `${moneySign(line.amount) > 0 ? "From" : "To"} ${name(account[1])}`;
}

/** The main line: the largest line (by absolute amount) running the row's
 * way — on a deposit the largest positive line, on a payment the largest
 * negative one — or, when no line does, the largest line. */
export function mainSplitLine(
  lines: readonly SplitBriefLine[],
  rowAmount: string | null | undefined,
): SplitBriefLine | null {
  const largest = (of: readonly SplitBriefLine[]) =>
    of.reduce<SplitBriefLine | null>(
      (best, line) => (best === null || compareMoney(absMoney(line.amount), absMoney(best.amount)) > 0 ? line : best),
      null,
    );
  const sign = moneySign(rowAmount);
  return largest(lines.filter((line) => sign !== 0 && moneySign(line.amount) === sign)) ?? largest(lines);
}

/** What a screen reader hears of an account line still waiting for its bank
 * row; the card shows it under the line. */
const WAITING = "waiting for its bank transaction";

/** The cell's text and its full description. `label` is "Main line +n";
 * `lines` lists every line with its amount (an account line still waiting
 * for its bank row says so). A row whose lines did not come with it reads
 * "Split (n)". */
export function splitSummary(
  t: Pick<TransactionOut, "amount" | "split_lines"> & { split_brief?: SplitPresentationLine[] },
  name: PathName,
  currency?: string | null,
): { label: string; lines: string } {
  const lines = t.split_brief ?? [];
  const main = mainSplitLine(lines, t.amount);
  if (!main) return { label: `Split (${t.split_lines})`, lines: "" };
  const others = lines.length - 1;
  return {
    label: others > 0 ? `${splitLineName(main, name)} +${others}` : splitLineName(main, name),
    lines: lines
      .map(
        (line) =>
          `${splitLineName(line, name)} ${formatMoney(line.amount, { currency })}${line.confirmation ? ` (${line.confirmation})` : line.unbacked ? ` (${WAITING})` : ""}`,
      )
      .join("; "),
  };
}

export type SplitGroupKey = "income" | "expenses" | "transfers" | "other";

const GROUP_TITLES: Record<SplitGroupKey, string> = {
  income: "Income",
  expenses: "Expenses",
  transfers: "Transfers",
  other: "Other",
};

/** Where a line belongs on the card, by its target: an `[account]` line is a
 * transfer, a category under `income` or `expenses` (the two category roots,
 * DESIGN §3.2) is income or an expense, anything else is "Other". */
export function splitLineGroup(target: string): SplitGroupKey {
  if (/^\[.*\]$/.test(target)) return "transfers";
  const root = target.split(".")[0];
  return root === "income" ? "income" : root === "expenses" ? "expenses" : "other";
}

export type SplitCardLine = {
  name: string;
  /** The line's amount in the row's own sign (money in is positive). */
  amount: string;
  /** Whole percent of the total, shown only on a split of one group whose
   * lines all run the total's way; null otherwise. */
  share: number | null;
  /** An account line no bank row settles yet. */
  waiting: boolean;
  confirmation?: SplitPresentationLine["confirmation"];
  /** The line books to the account the row is seen from. */
  thisAccount: boolean;
  /** The line's own tags (#1728). */
  tags: TagBrief[];
};

export type SplitCardGroup = { key: SplitGroupKey; title: string; subtotal: string; lines: SplitCardLine[] };

export type SplitCardData = {
  count: number;
  /** Income, Expenses, Transfers, Other, the empty ones left out. */
  groups: SplitCardGroup[];
  /** The lines' sum: the split's bank amount on its own account. */
  total: string;
  /** "Deposited to <account>" for money in, "Paid from <account>" for money out. */
  totalLabel: string;
};

/** The split card's content (#1114): the lines grouped by what they are,
 * each group's lines largest first with its subtotal, and the total, which
 * is the bank amount on the split's own account. All sums are exact decimal
 * strings (lib/money), never floats. `seenFrom` marks the lines that book to
 * that account. Null for a row whose lines did not come with it. */
export function splitCard(
  t: {
    split_brief?: SplitPresentationLine[] | null;
    split_account_path?: string | null;
  },
  name: PathName,
  seenFrom?: string | null,
): SplitCardData | null {
  const lines = t.split_brief ?? [];
  if (lines.length === 0) return null;
  const total = sumMoney(lines.map((line) => line.amount));
  const sign = moneySign(total);
  const byGroup = new Map<SplitGroupKey, typeof lines>();
  for (const line of lines) {
    const key = splitLineGroup(line.target);
    byGroup.set(key, [...(byGroup.get(key) ?? []), line]);
  }
  const shares = byGroup.size === 1 && sign !== 0 && lines.every((line) => moneySign(line.amount) === sign);
  const order: SplitGroupKey[] = ["income", "expenses", "transfers", "other"];
  const groups = order
    .filter((key) => byGroup.has(key))
    .map((key) => {
      const of = [...byGroup.get(key)!].sort((a, b) => compareMoney(absMoney(b.amount), absMoney(a.amount)));
      return {
        key,
        title: GROUP_TITLES[key],
        subtotal: sumMoney(of.map((line) => line.amount)),
        lines: of.map((line) => ({
          name: splitLineName(line, name),
          amount: line.amount,
          share: shares ? percentOf(line.amount, total) : null,
          waiting: !!line.unbacked,
          confirmation: line.confirmation,
          thisAccount: !!seenFrom && line.target === `[${seenFrom}]`,
          tags: line.tags ?? [],
        })),
      };
    });
  const account = name(t.split_account_path);
  return {
    count: lines.length,
    groups,
    total,
    totalLabel: sign > 0 ? `Deposited to ${account}` : `Paid from ${account}`,
  };
}
