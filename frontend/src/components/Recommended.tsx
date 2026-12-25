/* Recommendations on a row (#1486, decision 412): one vocabulary for every
 * row suggestion, "Recommended split", "Recommended match" and "Recommended
 * transfer", each with a preview of what accepting it does, on hover and on
 * keyboard focus (a Detail card, decision 210). The register's Category
 * cell shows them; the Needs attention cards show the same preview on the
 * button that accepts one.
 *
 * A Detail card is visual only: each trigger carries the preview's words
 * for a screen reader (`previewWords`). */

import type { ReactNode } from "react";
import type { components } from "../api/schema";
import { formatDate } from "../lib/dates";
import { formatMoney, moneySign, negateMoney, sumMoney, typographicMinus } from "../lib/money";
import { categoryValueLabel, type PathName } from "../lib/names";
import { splitCard, splitLineName, type SplitCardData } from "../lib/splits";
import { cn } from "../lib/utils";
import { CHANGED_ROW, SplitCardBody, SplitCardGroups, SplitCardTotal } from "./SplitCard";
import { DetailCard } from "./Tooltip";

type MatchOut = components["schemas"]["MatchOut"];

export type RecommendedLine = { target: string; amount: string };

/** Where a recommended split's lines come from: a split of the payee's
 * (its date and amount), or a schedule's lines. */
export type SplitSource = {
  date?: string | null;
  amount?: string | null;
  payee?: string | null;
  schedule?: string | null;
};

/** "Copied from your Nov 19 split of Acme Payroll ($4,198.10)", or "Copied
 * from the schedule Acme Payroll". */
export function copiedFrom(source: SplitSource, currency?: string | null): string | null {
  if (source.schedule) return `Copied from the schedule ${source.schedule}`;
  const parts = ["Copied from your"];
  if (source.date) parts.push(formatDate(source.date));
  parts.push("split");
  if (source.payee) parts.push(`of ${source.payee}`);
  const text = parts.join(" ");
  return source.amount ? `${text} (${formatMoney(source.amount, { currency })})` : text;
}

/** A recommended split's lines as the split card shows a split (grouped,
 * the total equal to the row), headed "Recommended split". */
export function RecommendedSplitBody({
  lines,
  accountPath,
  source,
  currency,
  pathName,
}: {
  lines: RecommendedLine[];
  accountPath: string | null | undefined;
  source: SplitSource;
  currency?: string | null;
  pathName: PathName;
}) {
  const card = splitCard(
    {
      split_brief: lines.map((line) => ({ ...line, unbacked: false })),
      split_account_path: accountPath ?? null,
    },
    pathName,
  );
  if (!card) return null;
  return (
    <SplitCardBody
      card={card}
      currency={currency}
      title="Recommended split"
      sub={copiedFrom(source, currency)}
    />
  );
}

/** The words a screen reader hears for a recommended split. */
export function splitWords(
  lines: RecommendedLine[],
  source: SplitSource,
  pathName: PathName,
  currency?: string | null,
): string {
  const named = lines
    .map((line) => `${lineName(line.target, pathName)} ${signed(line.amount, currency)}`)
    .join(", ");
  return [`Lines: ${named}`, `total ${signed(sumMoney(lines.map((l) => l.amount)), currency)}`, copiedFrom(source, currency)]
    .filter(Boolean)
    .join(". ");
}

function lineName(target: string, pathName: PathName): string {
  return /^\[.*\]$/.test(target) ? `To ${pathName(target.slice(1, -1))}` : pathName(target);
}

function signed(value: string, currency?: string | null): string {
  return typographicMinus(formatMoney(value, { currency, signDisplay: "always" }));
}

function Row({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="flex justify-between gap-4">
      <span className="min-w-0 text-muted-foreground">{label}</span>
      <span className="min-w-0 text-right font-medium tabular-nums">{children}</span>
    </div>
  );
}

type PreviewedMatch = Pick<
  MatchOut,
  | "schedule_name"
  | "expected_payee"
  | "expected_description"
  | "expected_date"
  | "expected_row_amount"
  | "variance"
  | "recorded_category"
  | "recorded_lines"
  | "asks_first"
>;

/** The tag on lines the match does not write yet: the schedule asks when
 * the amount differs, and the row's split card proposes them afterwards. */
const ASKS_FIRST = "asks you first";

/** What a recommended match makes of the row (#1573, decision 426): the
 * schedule or entry it matches, the scheduled and the bank amount with
 * their difference, and the category or lines the row is recorded as, the
 * line the difference is on tinted. The server computes the lines; `amount`
 * is the bank row's. */
export function RecommendedMatchBody({
  match,
  amount,
  currency,
  pathName,
}: {
  match: PreviewedMatch;
  amount: string;
  currency?: string | null;
  pathName: PathName;
}) {
  const card = splitCard(
    {
      split_brief: (match.recorded_lines ?? []).map((line) => ({
        target: line.target,
        amount: line.amount,
        unbacked: false,
        change: line.difference
          ? { difference: line.difference, scheduled: line.scheduled_amount ?? null }
          : undefined,
      })),
    },
    pathName,
  );
  const rest = card ? unplaced(match, amount) : null;
  return (
    <div className="flex flex-col gap-3">
      <div className="flex flex-col gap-0.5">
        <span className="font-semibold">Recommended match</span>
        <span className="text-xs leading-4 text-muted-foreground">{matchSubject(match)}</span>
      </div>
      <dl className="flex justify-between gap-3 rounded-md bg-muted/50 p-2">
        {matchFigures(match, amount).map(([label, value]) => (
          <div key={label} className="flex min-w-0 flex-col">
            <dt className="text-xs leading-4 text-muted-foreground">{label}</dt>
            <dd className="whitespace-nowrap font-medium tabular-nums">{signed(value, currency)}</dd>
          </div>
        ))}
      </dl>
      {card ? (
        <>
          <div className="flex items-center justify-between gap-4">
            <span className="font-semibold">Recorded as</span>
            {match.asks_first && (
              <span className="rounded-full bg-warning-soft px-2 text-xs font-medium leading-5 text-warning">
                {ASKS_FIRST}
              </span>
            )}
          </div>
          <SplitCardGroups card={withoutShares(card)} currency={currency} />
          {rest && (
            <div className={cn(CHANGED_ROW, "flex justify-between gap-4 font-medium")}>
              <span className="text-warning">Left to place</span>
              <span className="whitespace-nowrap">{signed(rest, currency)}</span>
            </div>
          )}
          <SplitCardTotal label={`Total · ${bankSide(amount)}`} value={amount} currency={currency} />
        </>
      ) : (
        match.recorded_category && (
          <Row label="Category">{categoryValueLabel(match.recorded_category, pathName)}</Row>
        )
      )}
    </div>
  );
}

/** Every line shows its amount alone: a share says nothing about a match. */
function withoutShares(card: SplitCardData): SplitCardData {
  return {
    ...card,
    groups: card.groups.map((g) => ({ ...g, lines: g.lines.map((line) => ({ ...line, share: null })) })),
  };
}

/** What the lines leave of the bank amount: only when the schedule has no
 * category line to put a difference on, so its split card asks for one. */
function unplaced(match: PreviewedMatch, amount: string): string | null {
  const rest = sumMoney([amount, ...(match.recorded_lines ?? []).map((line) => negateMoney(line.amount))]);
  return moneySign(rest) === 0 ? null : rest;
}

function bankSide(amount: string): string {
  return moneySign(amount) < 0 ? "this payment" : "this deposit";
}

/** "Acme Payroll · scheduled Dec 21, 2026"; an entry that is not a
 * schedule's by its payee or description and its date alone. */
function matchSubject(match: PreviewedMatch): string {
  const name = match.schedule_name ?? match.expected_payee ?? match.expected_description ?? "An expected row";
  if (!match.expected_date) return name;
  return `${name} · ${match.schedule_name ? "scheduled " : ""}${formatDate(match.expected_date)}`;
}

/** The figures over the lines: scheduled, the bank row's, and the
 * difference when there is one. */
function matchFigures(match: PreviewedMatch, amount: string): [string, string][] {
  const out: [string, string][] = [];
  if (match.expected_row_amount) {
    out.push([match.schedule_name ? "Scheduled" : "Expected", match.expected_row_amount]);
  }
  out.push([moneySign(amount) < 0 ? "This payment" : "This deposit", amount]);
  if (match.variance && moneySign(match.variance) !== 0) out.push(["Difference", match.variance]);
  return out;
}

/** The words a screen reader hears for a recommended match. */
export function matchWords(
  match: PreviewedMatch,
  amount: string,
  pathName: PathName,
  currency?: string | null,
): string {
  const parts = [
    matchSubject(match),
    matchFigures(match, amount)
      .map(([label, value]) => `${label} ${signed(value, currency)}`)
      .join(", "),
  ];
  const lines = match.recorded_lines ?? [];
  if (lines.length) {
    const named = lines.map((line) => {
      const text = `${splitLineName({ ...line, unbacked: false }, pathName)} ${signed(line.amount, currency)}`;
      if (!line.difference) return text;
      return line.scheduled_amount
        ? `${text} (difference ${signed(line.difference, currency)}, scheduled ${signed(line.scheduled_amount, currency)})`
        : `${text} (added line)`;
    });
    const rest = unplaced(match, amount);
    if (rest) named.push(`Left to place ${signed(rest, currency)}`);
    parts.push(`Recorded as${match.asks_first ? ` (${ASKS_FIRST})` : ""}: ${named.join(", ")}`);
    parts.push(`Total ${signed(amount, currency)}`);
  } else if (match.recorded_category) {
    parts.push(`Category ${categoryValueLabel(match.recorded_category, pathName)}`);
  }
  return parts.join(". ");
}

/** The other side of a recommended transfer: its account, its row's date
 * and the bank's text. */
export type TransferSide = {
  direction: "to" | "from";
  account: string | null | undefined;
  date: string | null | undefined;
  text: string | null | undefined;
  amount: string;
};

export function RecommendedTransferBody({
  side,
  currency,
}: {
  side: TransferSide;
  currency?: string | null;
}) {
  return (
    <div className="flex flex-col gap-3">
      <div className="flex flex-col gap-0.5">
        <span className="font-semibold">Recommended transfer</span>
        <span className="text-xs leading-4 text-muted-foreground">{transferSubject(side)}</span>
      </div>
      <div className="flex flex-col gap-1 rounded-md bg-muted/50 p-2">
        {side.date && <Row label="Its row">{formatDate(side.date)}</Row>}
        {side.text && <Row label="Bank text">{side.text}</Row>}
        <Row label="Its amount">{signed(side.amount, currency)}</Row>
      </div>
    </div>
  );
}

function transferSubject(side: TransferSide): string {
  return `A transfer ${side.direction} ${side.account ?? "another account"}`;
}

/** The words a screen reader hears for a recommended transfer. */
export function transferWords(side: TransferSide, currency?: string | null): string {
  return [
    transferSubject(side),
    side.date ? `its row ${formatDate(side.date)}` : null,
    side.text ? `bank text ${side.text}` : null,
    signed(side.amount, currency),
  ]
    .filter(Boolean)
    .join(", ");
}

/** A recommendation's trigger in the Category cell: a quiet chip, its
 * preview on hover and focus. A button when it opens something (the split
 * card's panel), else a label Tab reaches. */
export function RecommendedChip({
  label,
  card,
  words,
  onClick,
  expanded,
}: {
  label: string;
  card: ReactNode;
  words: string;
  onClick?: () => void;
  expanded?: boolean;
}) {
  const chip =
    "inline-flex items-center rounded-full border border-dashed border-primary bg-primary/5 px-2.5 py-0.5 text-xs font-medium text-primary";
  const inner = (
    <>
      {label}
      <span className="sr-only">. {words}</span>
    </>
  );
  return (
    <DetailCard card={card} focusable={!onClick}>
      {onClick ? (
        <button
          type="button"
          className={cn(chip, "hover:bg-primary/10 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring")}
          aria-expanded={expanded}
          onClick={onClick}
        >
          {inner}
        </button>
      ) : (
        // Not a control: a word with its preview, never drawn as a button.
        <span className="text-xs font-medium text-primary underline decoration-dotted underline-offset-4">
          {inner}
        </span>
      )}
    </DetailCard>
  );
}
