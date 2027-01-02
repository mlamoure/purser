import { createContext, useContext, useId, type ReactNode } from "react";
import { attentionCardId } from "./attentionLink";
import { cn } from "../lib/utils";
import { formatDate, formatDueDate } from "../lib/dates";
import { EstimatedDate } from "./EstimatedAmount";
import { Button } from "./ui";
import { Menu, MenuContent, MenuTrigger } from "./Menu";

export const AttentionRows = createContext<{
  open: string | null;
  setOpen: (id: string | null) => void;
} | null>(null);

export type RetainedAttentionRow<T> = { row: T; position: number };

/** Keep decided rows in their visible places when a refresh removes them. */
export function insertRetainedRows<T>(
  rows: readonly T[],
  retained: Iterable<RetainedAttentionRow<T>>,
  keyOf: (row: T) => string,
): T[] {
  const shown = [...rows];
  const live = new Set(rows.map(keyOf));
  const missing = [...retained].filter(({ row }) => !live.has(keyOf(row)));
  for (const { row, position } of missing.sort((a, b) => a.position - b.position))
    shown.splice(position < 0 ? shown.length : position, 0, row);
  return shown;
}

const columns = "grid grid-cols-[minmax(0,1fr)_auto] items-baseline gap-x-3 gap-y-1 px-3 py-2 sm:grid-cols-[minmax(0,1fr)_minmax(0,1.75fr)_5rem_7rem_minmax(0,2fr)]";

export function AttentionColumnHeadings({ why, date }: { why: string; date: string }) {
  return (
    <div className={cn(columns, "hidden text-xs text-muted-foreground sm:grid")} aria-hidden="true">
      <span>Payee</span><span>{why}</span><span>{date}</span><span className="text-right">Amount</span>
    </div>
  );
}

export function AttentionRow({
  id, name, why, date, dateEstimated, amount, negative, actions, details, result, questionWaiting,
}: {
  id: string;
  name: ReactNode;
  why?: ReactNode;
  date?: string | null;
  /** The date is an estimate and reads "around Jan 20" (decision 504). */
  dateEstimated?: boolean | null;
  negative?: boolean;
  amount?: ReactNode;
  actions?: ReactNode;
  details?: ReactNode;
  result?: ReactNode;
  questionWaiting?: boolean;
}) {
  const selection = useContext(AttentionRows);
  const panelId = useId();
  const expandable = details != null;
  const open = expandable && selection?.open === id;
  const waiting = expandable && !open && questionWaiting;
  const dateLabel = formatDueDate(date, dateEstimated);
  const shortDate = formatDate(date).replace(/, \d{4}$/, "");
  const toggle = () => selection?.setOpen(open ? null : id);
  return (
    <div id={attentionCardId(id)} data-attention-line className="min-w-0 border-t border-border/70 text-sm">
      <div
        className={cn(columns, expandable && "cursor-pointer hover:bg-muted/50", open && "bg-muted/60")}
        onClick={(e) => {
          if (expandable && !(e.target as Element).closest("button, a, input, select, label, [role=menuitem]"))
            toggle();
        }}
      >
        {expandable ? (
          <button
            id={panelId + "-label"}
            type="button"
            className="col-start-1 min-w-0 break-words rounded text-left font-semibold focus-visible:ring-2 focus-visible:ring-ring"
            aria-expanded={open}
            aria-controls={panelId}
            aria-describedby={waiting ? panelId + "-waiting" : undefined}
            onClick={toggle}
          >
            {name}
          </button>
        ) : <span className="col-start-1 min-w-0 break-words font-semibold">{name}</span>}
        <div className="col-start-1 row-start-2 min-w-0 break-words text-muted-foreground sm:col-start-2 sm:row-start-1">
          {result || why}
          {waiting && <span id={panelId + "-waiting"} className="ml-2 font-medium text-primary">Question waiting</span>}
        </div>
        <span className="col-start-2 row-start-2 text-muted-foreground sm:col-start-3 sm:row-start-1">{date && <time aria-label={dateLabel} dateTime={date} className={cn(!dateEstimated && "whitespace-nowrap")}>{dateEstimated ? <EstimatedDate text={shortDate} /> : shortDate}</time>}</span>
        <span className={cn("col-start-2 row-start-1 whitespace-nowrap text-right font-semibold tabular-nums sm:col-start-4", negative && "text-destructive")}>{amount && <><span className="sr-only">Amount </span>{amount}</>}</span>
        <div className={cn(
          "col-span-2 row-start-3 flex min-w-0 flex-wrap items-center gap-1.5 sm:col-span-1 sm:col-start-5 sm:row-start-1",
          !open && "[&_button.bg-primary]:bg-primary/10 [&_button.bg-primary]:text-primary",
        )}>{actions}</div>
      </div>
      {expandable && (
        <div id={panelId} hidden={!open} role="region" aria-labelledby={panelId + "-label"} className="mx-3 mb-2 space-y-2 rounded-md bg-muted/50 px-3 py-2">
          {open && details}
        </div>
      )}
    </div>
  );
}

export function AttentionMore({ name, children }: { name: string; children: ReactNode }) {
  return (
    <Menu>
      <MenuTrigger asChild>
        <Button type="button" size="sm" variant="ghost" aria-label={`More actions for ${name}`}>More</Button>
      </MenuTrigger>
      <MenuContent>{children}</MenuContent>
    </Menu>
  );
}
