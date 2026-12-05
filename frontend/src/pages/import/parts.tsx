/* Small parts the Import page's steps share: the step rail, the notice
 * boxes, the file chip, group headings and category path labels. Colors come
 * from the theme tokens only, so each works in light and dark. */

import type { ReactNode } from "react";
import { AlertTriangle, Check, CircleCheck, Database, FileText } from "lucide-react";
import { cn } from "../../lib/utils";
import { pathLeafLabel } from "../../lib/labels";
import type { Step } from "./useImportFlow";

const STEP_NAMES: Record<string, string> = {
  file: "File",
  accounts: "Accounts",
  categories: "Categories",
  investments: "Investments",
  review: "Review",
};

/** Where the person is, which steps are done, and how many decisions each
 * later step holds. An ordered list; the current step is `aria-current`. */
export function StepRail({
  steps,
  current,
  needs,
}: {
  steps: Step[];
  current: Step;
  needs: Partial<Record<Step, number>>;
}) {
  const at = current === "importing" || current === "result" ? steps.length - (current === "result" ? 0 : 1) : steps.indexOf(current);
  return (
    <ol aria-label="Import steps" className="mb-5 flex flex-wrap items-center gap-1">
      {steps.map((step, i) => {
        const done = i < at || current === "result";
        const isCurrent = i === at && current !== "result";
        const left = needs[step] ?? 0;
        return (
          <li key={step} className="flex items-center gap-1">
            {i > 0 && <span aria-hidden className="h-px w-4 bg-border" />}
            <span
              aria-current={isCurrent ? "step" : undefined}
              className={cn(
                "flex items-center gap-2 rounded-full py-1.5 pl-1.5 pr-3 text-sm font-medium text-muted-foreground",
                isCurrent && "bg-primary/10 font-semibold text-primary",
              )}
            >
              <span
                className={cn(
                  "inline-flex h-6 w-6 items-center justify-center rounded-full border border-border bg-card text-xs font-semibold",
                  done && "border-transparent bg-success-soft text-success",
                  isCurrent && "border-transparent bg-primary text-primary-foreground",
                )}
              >
                {done ? <Check aria-label="done" className="h-3.5 w-3.5" /> : i + 1}
              </span>
              {STEP_NAMES[step]}
              {!done && left > 0 && (
                <span className="text-xs font-medium text-warning">{left} to decide</span>
              )}
            </span>
          </li>
        );
      })}
    </ol>
  );
}

type Tone = "warn" | "error" | "ok" | "note";

const TONES: Record<Tone, string> = {
  warn: "border-warning/40 bg-warning-soft/60",
  error: "border-destructive/40 bg-destructive-soft/70",
  ok: "border-success/35 bg-success-soft/60",
  note: "border-border bg-muted/50",
};

/** A notice: amber to read first, red for a refusal, green when done. */
export function Notice({
  tone,
  heading,
  children,
  className,
}: {
  tone: Tone;
  heading?: ReactNode;
  children?: ReactNode;
  className?: string;
}) {
  const Icon = tone === "ok" ? CircleCheck : AlertTriangle;
  return (
    <div
      role={tone === "error" ? "alert" : undefined}
      className={cn("rounded-md border p-3 text-sm", TONES[tone], className)}
    >
      {heading && (
        <div className="flex items-center gap-2 font-semibold">
          {tone !== "note" && (
            <Icon
              aria-hidden
              className={cn(
                "h-4 w-4 shrink-0",
                tone === "warn" && "text-warning",
                tone === "error" && "text-destructive",
                tone === "ok" && "text-success",
              )}
            />
          )}
          {heading}
        </div>
      )}
      {children && <div className={cn(heading && "mt-1.5")}>{children}</div>}
    </div>
  );
}

/** The chosen file: its name, what it is, and a way to start over. */
export function FileChip({
  name,
  quicken,
  detail,
  onReplace,
}: {
  name: string;
  quicken: boolean;
  detail: ReactNode;
  onReplace?: () => void;
}) {
  const Icon = quicken ? Database : FileText;
  return (
    <div className="flex flex-wrap items-center gap-3 rounded-lg border border-border bg-card px-3 py-2.5">
      <span className="inline-flex h-8 w-8 items-center justify-center rounded-md bg-muted text-muted-foreground">
        <Icon aria-hidden className="h-4 w-4" />
      </span>
      <div className="min-w-0">
        <div className="font-semibold">
          {name}
          {quicken && (
            <span className="ml-2 rounded-full bg-muted px-2.5 py-0.5 text-xs font-medium text-muted-foreground">
              Quicken for Mac
            </span>
          )}
        </div>
        <div className="text-xs text-muted-foreground">{detail}</div>
      </div>
      <span className="flex-1" />
      {onReplace && (
        <button
          type="button"
          onClick={onReplace}
          className="h-8 rounded-md px-3 text-xs font-medium hover:bg-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        >
          Choose another file
        </button>
      )}
    </div>
  );
}

/** A heading row inside a table: "Needs you · 3". */
export function GroupRow({
  colSpan,
  label,
  count,
  attention = false,
}: {
  colSpan: number;
  label: string;
  count: number;
  attention?: boolean;
}) {
  return (
    <tr>
      <th
        colSpan={colSpan}
        scope="colgroup"
        className={cn(
          "border-b border-border px-3 pb-1.5 pt-3.5 text-left text-xs font-semibold uppercase tracking-wide text-muted-foreground",
          attention && "text-warning",
        )}
      >
        <span className="inline-flex items-center gap-2">
          {attention && <AlertTriangle aria-hidden className="h-4 w-4" />}
          {label} · {count}
        </span>
      </th>
    </tr>
  );
}

/** The bar at the bottom of a step. */
export function Footer({ children }: { children: ReactNode }) {
  return (
    <div className="mt-5 flex flex-wrap items-center gap-3 border-t border-border pt-4">{children}</div>
  );
}

/** A category path as names: the name each level has in Purser, else its
 * label as words ("expenses.auto.fuel" → "Expenses › Auto › Fuel"). */
export function pathLabel(path: string, names: Map<string, string>): string {
  const parts = path.split(".");
  return parts
    .map((_, i) => {
      const prefix = parts.slice(0, i + 1).join(".");
      return names.get(prefix) ?? pathLeafLabel(prefix);
    })
    .join(" › ");
}

/** A count as a person reads it: 46,912. */
export const n = (value: number) => value.toLocaleString("en-US");

/** A count and its noun: "1 row", "46,912 rows". */
export const count = (value: number, one: string, many = `${one}s`) => `${n(value)} ${value === 1 ? one : many}`;
