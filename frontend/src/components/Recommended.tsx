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
import { ChevronRight } from "lucide-react";
import type { components } from "../api/schema";
import { formatDate } from "../lib/dates";
import { absMoney, formatMoney, moneySign, sumMoney, typographicMinus } from "../lib/money";
import { categoryValueLabel, type PathName } from "../lib/names";
import { splitCard, type SplitCardData } from "../lib/splits";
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

function Row({ label, children, adjacent }: { label: string; children: ReactNode; adjacent?: boolean }) {
  return (
    <div className={cn("flex", adjacent ? "gap-2" : "justify-between gap-4")}>
      <span className="min-w-0 text-muted-foreground">{label}</span>
      <span className={cn("min-w-0 font-medium tabular-nums", !adjacent && "text-right")}>{children}</span>
    </div>
  );
}

type Placement = NonNullable<MatchOut["difference_placement"]>;

export type PreviewedMatch = Pick<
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
  | "difference_placement"
>;

/** The note on the line the split card will propose: the schedule asks when
 * the amount differs, so the match does not write the lines yet. */
const ASKS_FIRST = "asks you first";

/** A line that has no category yet: the placeholder of either direction. */
function isUncategorized(target: string | null | undefined): boolean {
  return target === "income.uncategorized" || target === "expenses.uncategorized";
}

function takerName(placement: Placement, pathName: PathName): string {
  if (!placement.target) return "Left to place";
  return isUncategorized(placement.target) ? "Uncategorized" : lineName(placement.target, pathName);
}

/** What a match does with the difference, first on every surface (#1836,
 * decision 493): "$6.40 less than scheduled" and "Goes to: Salary". The
 * server decides it (`difference_placement`); null with no difference. */
export function matchEffect(
  match: PreviewedMatch,
  pathName: PathName,
  currency?: string | null,
): { amount: string; goes: string | null } | null {
  const placement = match.difference_placement;
  if (!placement) return null;
  const than =
    placement.against === "lines" ? "the lines" : match.schedule_name ? "scheduled" : "expected";
  const amount = `${formatMoney(absMoney(placement.amount), { currency })} ${placement.more ? "more" : "less"} than ${than}`;
  const goes =
    placement.goes === "category"
      ? null
      : placement.goes === "ask"
        ? "Asks you where it goes"
        : placement.goes === "left"
          ? "Left to place"
          : `Goes to: ${takerName(placement, pathName)}`;
  return { amount, goes };
}

export function MatchEffect({
  match,
  currency,
  pathName,
  warns,
}: {
  match: PreviewedMatch;
  currency?: string | null;
  pathName: PathName;
  warns?: boolean;
}) {
  const effect = matchEffect(match, pathName, currency);
  if (!effect) return null;
  return (
    <p className="font-medium">
      <span className={warns ? "text-warning" : undefined}>{effect.amount}.</span>
      {effect.goes && ` ${effect.goes}`}
    </p>
  );
}

/** The lines the match does not change, as a split shows them. */
function unchanged(match: PreviewedMatch) {
  return (match.recorded_lines ?? []).filter((line) => !line.difference);
}

function unchangedWords(match: PreviewedMatch): string {
  const count = unchanged(match).length;
  return `${count} unchanged line${count === 1 ? "" : "s"}`;
}

/** The line that takes the difference, marked: "Added" when it was added for
 * it, else its new and its scheduled amount. */
function TakerRow({ placement, currency, pathName }: { placement: Placement; currency?: string | null; pathName: PathName }) {
  const notes = [
    placement.goes === "ask" ? ASKS_FIRST : null,
    placement.goes === "added" ? "Added" : null,
    placement.scheduled_amount ? `scheduled ${signed(placement.scheduled_amount, currency)}` : null,
  ].filter(Boolean);
  return (
    <div className={CHANGED_ROW} data-testid="changed-line">
      <div className="flex justify-between gap-4 font-medium">
        <span className="min-w-0 break-words">{takerName(placement, pathName)}</span>
        <span className="shrink-0 whitespace-nowrap tabular-nums">
          {signed(placement.new_amount ?? placement.amount, currency)}
        </span>
      </div>
      {notes.length > 0 && <div className="text-xs leading-4 text-warning">{notes.join(" · ")}</div>}
    </div>
  );
}

/** What the bank row is recorded as (#1836): the line that takes the
 * difference first, the unchanged ones behind their count, and the total.
 * One category needs no table. A Detail card holds no controls, so there the
 * count is only words; `open` and `onToggle` make it a button. */
export function MatchLines({
  match,
  amount,
  currency,
  pathName,
  open,
  onToggle,
  adjacentCategory,
}: {
  match: PreviewedMatch;
  amount: string;
  currency?: string | null;
  pathName: PathName;
  open?: boolean;
  onToggle?: () => void;
  adjacentCategory?: boolean;
}) {
  const lines = unchanged(match);
  const placement = match.difference_placement;
  if (!(match.recorded_lines ?? []).length) {
    return match.recorded_category ? (
      <Row label="Category" adjacent={adjacentCategory}>{categoryValueLabel(match.recorded_category, pathName)}</Row>
    ) : null;
  }
  const card = open
    ? splitCard(
        { split_brief: lines.map((line) => ({ target: line.target, amount: line.amount, unbacked: false })) },
        pathName,
      )
    : null;
  return (
    <div className="flex flex-col gap-2">
      {placement && <TakerRow placement={placement} currency={currency} pathName={pathName} />}
      {lines.length > 0 &&
        (onToggle ? (
          <button
            type="button"
            className="flex items-center gap-1 self-start rounded text-muted-foreground hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            aria-expanded={!!open}
            onClick={onToggle}
          >
            <ChevronRight aria-hidden="true" className={cn("size-3.5 transition-transform", open && "rotate-90")} />
            {unchangedWords(match)}
          </button>
        ) : (
          <span className="text-muted-foreground">{unchangedWords(match)}</span>
        ))}
      {card && <SplitCardGroups card={withoutShares(card)} currency={currency} />}
      <SplitCardTotal label={`Total · ${bankSide(amount)}`} value={amount} currency={currency} />
    </div>
  );
}

/** What a recommended match makes of the row (#1573, decisions 426 and 493):
 * the schedule or entry it matches, where the difference goes, the scheduled
 * and the bank amount, and the category or lines the row is recorded as. The
 * server computes all of it; `amount` is the bank row's. */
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
  return (
    <div className="flex flex-col gap-3">
      <div className="flex flex-col gap-0.5">
        <span className="font-semibold">Recommended match</span>
        <span className="text-xs leading-4 text-muted-foreground">{matchSubject(match)}</span>
      </div>
      <MatchEffect match={match} currency={currency} pathName={pathName} />
      <MatchFigures match={match} amount={amount} currency={currency} />
      <MatchLines match={match} amount={amount} currency={currency} pathName={pathName} />
    </div>
  );
}

export function MatchFigures({ match, amount, currency }: { match: PreviewedMatch; amount: string; currency?: string | null }) {
  return (
    <dl className="flex justify-between gap-3 rounded-md bg-muted/50 p-2">
      {matchFigures(match, amount).map(([label, value]) => (
        <div key={label} className="flex min-w-0 flex-col">
          <dt className="text-xs leading-4 text-muted-foreground">{label}</dt>
          <dd className="whitespace-nowrap font-medium tabular-nums">{signed(value, currency)}</dd>
        </div>
      ))}
    </dl>
  );
}

/** Every line shows its amount alone: a share says nothing about a match. */
function withoutShares(card: SplitCardData): SplitCardData {
  return {
    ...card,
    groups: card.groups.map((g) => ({ ...g, lines: g.lines.map((line) => ({ ...line, share: null })) })),
  };
}

function bankSide(amount: string): string {
  return moneySign(amount) < 0 ? "this payment" : "this deposit";
}

/** "Acme Payroll · scheduled Dec 21, 2026"; an entry that is not a
 * schedule's by its payee or description and its date alone. */
export function matchSubject(match: PreviewedMatch): string {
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

/** The words a screen reader hears for a recommended match: the preview's
 * facts in the preview's order. */
export function matchWords(
  match: PreviewedMatch,
  amount: string,
  pathName: PathName,
  currency?: string | null,
): string {
  const effect = matchEffect(match, pathName, currency);
  const placement = match.difference_placement;
  const parts = [
    matchSubject(match),
    ...(effect ? [effect.amount, effect.goes] : []),
    matchFigures(match, amount)
      .map(([label, value]) => `${label} ${signed(value, currency)}`)
      .join(", "),
  ];
  if ((match.recorded_lines ?? []).length) {
    if (placement) {
      parts.push(
        [
          `${takerName(placement, pathName)} ${signed(placement.new_amount ?? placement.amount, currency)}`,
          placement.goes === "ask" ? ASKS_FIRST : null,
          placement.goes === "added" ? "added" : null,
          placement.scheduled_amount ? `scheduled ${signed(placement.scheduled_amount, currency)}` : null,
        ]
          .filter(Boolean)
          .join(", "),
      );
    }
    if (unchanged(match).length) parts.push(unchangedWords(match));
    parts.push(`Total ${signed(amount, currency)}`);
  } else if (match.recorded_category) {
    parts.push(`Category ${categoryValueLabel(match.recorded_category, pathName)}`);
  }
  return parts.filter(Boolean).join(". ");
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
        {side.date && <Row label="Its date">{formatDate(side.date)}</Row>}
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
    side.date ? `its date ${formatDate(side.date)}` : null,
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
