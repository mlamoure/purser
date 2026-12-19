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
import { formatMoney, moneySign, sumMoney, typographicMinus } from "../lib/money";
import { categoryValueLabel, type PathName } from "../lib/names";
import { splitCard } from "../lib/splits";
import { cn } from "../lib/utils";
import { SplitCardBody } from "./SplitCard";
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
  hint,
}: {
  lines: RecommendedLine[];
  accountPath: string | null | undefined;
  source: SplitSource;
  currency?: string | null;
  pathName: PathName;
  hint?: string;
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
      hint={hint}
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

function Row({ label, children, strong }: { label: string; children: ReactNode; strong?: boolean }) {
  return (
    <div className={cn("flex justify-between gap-4", strong && "font-semibold")}>
      <span className="min-w-0 text-muted-foreground">{label}</span>
      <span className="min-w-0 text-right font-medium tabular-nums">{children}</span>
    </div>
  );
}

/** What a recommended match makes of the row: the schedule or entry it
 * settles, its date and amount, the category or lines the row takes, and
 * the difference. */
export function RecommendedMatchBody({
  match,
  accountPath,
  currency,
  pathName,
  hint,
}: {
  match: Pick<
    MatchOut,
    | "schedule_name"
    | "expected_payee"
    | "expected_description"
    | "expected_date"
    | "expected_amount"
    | "variance"
    | "expected_category"
    | "expected_lines"
  >;
  accountPath?: string | null;
  currency?: string | null;
  pathName: PathName;
  hint?: string;
}) {
  const what = matchSubject(match);
  const lines = match.expected_lines ?? [];
  const difference = match.variance && moneySign(match.variance) !== 0 ? match.variance : null;
  return (
    <div className="flex flex-col gap-3">
      <div className="flex flex-col gap-0.5">
        <span className="font-semibold">Recommended match</span>
        <span className="text-xs leading-4 text-muted-foreground">{what}</span>
      </div>
      <div className="flex flex-col gap-1 rounded-md bg-muted/50 p-2">
        {match.expected_date && <Row label="Expected">{formatDate(match.expected_date)}</Row>}
        {match.expected_amount && <Row label="Amount">{signed(match.expected_amount, currency)}</Row>}
        {match.expected_category && (
          <Row label="Category">{categoryValueLabel(match.expected_category, pathName)}</Row>
        )}
        {difference && <Row label="Difference">{signed(difference, currency)}</Row>}
      </div>
      {lines.length > 0 && (
        <RecommendedSplitBody
          lines={lines}
          accountPath={accountPath}
          source={{ schedule: match.schedule_name }}
          currency={currency}
          pathName={pathName}
        />
      )}
      {hint && <span className="-mt-1 text-xs leading-4 text-muted-foreground">{hint}</span>}
    </div>
  );
}

function matchSubject(match: Pick<MatchOut, "schedule_name" | "expected_payee" | "expected_description">) {
  const name = match.schedule_name ?? match.expected_payee ?? match.expected_description ?? "an expected row";
  return match.schedule_name ? `Pays the scheduled ${name}` : `Settles ${name}`;
}

/** The words a screen reader hears for a recommended match. */
export function matchWords(
  match: Pick<
    MatchOut,
    | "schedule_name"
    | "expected_payee"
    | "expected_description"
    | "expected_date"
    | "expected_amount"
    | "variance"
    | "expected_category"
    | "expected_lines"
  >,
  pathName: PathName,
  currency?: string | null,
): string {
  const parts = [matchSubject(match)];
  if (match.expected_date) parts.push(`expected ${formatDate(match.expected_date)}`);
  if (match.expected_amount) parts.push(signed(match.expected_amount, currency));
  if (match.expected_category) parts.push(`category ${categoryValueLabel(match.expected_category, pathName)}`);
  if (match.expected_lines?.length) parts.push(splitWords(match.expected_lines, { schedule: match.schedule_name }, pathName, currency));
  if (match.variance && moneySign(match.variance) !== 0) parts.push(`difference ${signed(match.variance, currency)}`);
  return parts.join(", ");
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
  hint,
}: {
  side: TransferSide;
  currency?: string | null;
  hint?: string;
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
      {hint && <span className="-mt-1 text-xs leading-4 text-muted-foreground">{hint}</span>}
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
