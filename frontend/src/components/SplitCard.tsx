/* The split card (#1114, decision 210): what a split row's hover shows, as a
 * Detail card (components/Tooltip.tsx). Its lines grouped Income / Expenses
 * / Transfers with each group's subtotal (no headings when every line is of
 * one kind: each line's share instead), an account line still waiting for
 * its bank row marked under it, and the total the bank amount on the split's
 * own account. The content comes from lib/splits' splitCard. */

import type { ReactNode } from "react";
import { formatMoney, moneySign, typographicMinus } from "../lib/money";
import type { LineChange, SplitCardData, SplitCardLine } from "../lib/splits";
import { cn } from "../lib/utils";

/** An amount with its sign: "+$6,250.00" in the success colour for money
 * in, "−$812.40" (a real minus sign) for money out. */
function Signed({ value, currency, className }: { value: string; currency?: string | null; className?: string }) {
  const sign = moneySign(value);
  return (
    <span className={cn("shrink-0 whitespace-nowrap text-right", sign > 0 && "text-success", className)}>
      {typographicMinus(formatMoney(value, { currency, signDisplay: "always" }))}
    </span>
  );
}

/** A tinted row: the line a recommended match's difference is on. */
export const CHANGED_ROW = "-mx-2 rounded-md bg-warning-soft px-2 py-1";

function ChangedLine({ line, change, currency }: { line: SplitCardLine; change: LineChange; currency?: string | null }) {
  const money = (value: string) => typographicMinus(formatMoney(value, { currency, signDisplay: "always" }));
  return (
    <div className={CHANGED_ROW} data-testid="changed-line">
      <div className="flex justify-between gap-4 font-medium">
        <span className="min-w-0 break-words">{line.name}</span>
        <Signed value={line.amount} currency={currency} />
      </div>
      <div className="flex justify-between gap-4 text-xs leading-4">
        <span className="text-warning">
          {change.scheduled === null ? "added line" : `difference ${money(change.difference)}`}
        </span>
        {change.scheduled !== null && <s className="text-muted-foreground">{money(change.scheduled)}</s>}
      </div>
    </div>
  );
}

function Line({ line, currency, shares }: { line: SplitCardLine; currency?: string | null; shares: boolean }) {
  if (line.change) return <ChangedLine line={line} change={line.change} currency={currency} />;
  const name = (
    <span className={cn("min-w-0 break-words", line.thisAccount && "flex items-center gap-2 font-medium")}>
      {line.name}
      {line.thisAccount && <span className="text-[11px] font-medium leading-4 text-success">this account</span>}
    </span>
  );
  return (
    <>
      <div
        className={cn(
          shares ? "grid grid-cols-[minmax(0,1fr)_40px_84px] gap-x-2" : "flex justify-between gap-4",
          line.thisAccount && "-mx-2 items-center rounded-md bg-success-soft px-2 py-0.5",
        )}
      >
        {name}
        {shares && <span className="text-right text-muted-foreground">{line.share}%</span>}
        <Signed value={line.amount} currency={currency} className={cn(line.thisAccount && "font-medium")} />
      </div>
      {line.waiting && (
        <div className="-mt-0.5 mb-0.5 flex items-center gap-1.5 text-xs leading-4 text-warning">
          <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-warning" />
          <span>Waiting for its bank row</span>
        </div>
      )}
    </>
  );
}

/** The card's content. `title` and `sub` replace the "Split into N lines"
 * header (the view from another account); `hint` is the quiet last line
 * saying what a click does, left out where the text is not a control. */
export function SplitCardBody({
  card,
  currency,
  title,
  sub,
  hint,
}: {
  card: SplitCardData;
  currency?: string | null;
  title?: string;
  sub?: ReactNode;
  hint?: string;
}) {
  return (
    <div className="flex flex-col gap-3.5">
      <div className="flex flex-col gap-0.5">
        <span className="font-semibold">{title ?? `Split into ${card.count} lines`}</span>
        {sub && <span className="text-xs leading-4 text-muted-foreground">{sub}</span>}
      </div>
      <SplitCardGroups card={card} currency={currency} />
      <SplitCardTotal label={card.totalLabel} value={card.total} currency={currency} />
      {hint && <span className="-mt-1 text-xs leading-4 text-muted-foreground">{hint}</span>}
    </div>
  );
}

/** The lines under their groups. */
export function SplitCardGroups({ card, currency }: { card: SplitCardData; currency?: string | null }) {
  const grouped = card.groups.length > 1;
  return (
    <>
      {card.groups.map((group) => (
        <div key={group.key} className="flex flex-col gap-1">
          {grouped && (
            <div className="flex justify-between gap-4 text-xs font-medium text-muted-foreground">
              <span>{group.title}</span>
              <span className="whitespace-nowrap">
                {typographicMinus(formatMoney(group.subtotal, { currency, signDisplay: "always" }))}
              </span>
            </div>
          )}
          {group.lines.map((line, i) => (
            <Line key={i} line={line} currency={currency} shares={!grouped && line.share !== null} />
          ))}
        </div>
      ))}
    </>
  );
}

export function SplitCardTotal({ label, value, currency }: { label: string; value: string; currency?: string | null }) {
  return (
    <div className="flex justify-between gap-4 border-t border-border pt-2.5 font-semibold">
      <span className="min-w-0">{label}</span>
      <Signed value={value} currency={currency} />
    </div>
  );
}
