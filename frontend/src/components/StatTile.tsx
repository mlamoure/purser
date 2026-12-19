import type { ComponentProps, ReactNode } from "react";
import { cn } from "../lib/utils";

const TONES = {
  default: "",
  positive: "text-success",
  negative: "text-destructive",
} as const;

/** A label, a figure and an optional line under it (#818): Assets and
 * Liabilities under the net worth, Income / Spending / Left over. The figure
 * arrives formatted (a money string from lib/money), never computed here.
 * Other props (a pick adapter's ref) go to the tile's element. */
export function StatTile({
  label,
  value,
  hint,
  tone = "default",
  className,
  ...rest
}: {
  label: ReactNode;
  value: ReactNode;
  hint?: ReactNode;
  tone?: keyof typeof TONES;
  className?: string;
} & Omit<ComponentProps<"div">, "children">) {
  return (
    <div {...rest} className={cn("flex min-w-0 flex-col gap-0.5", className)}>
      <span className="text-xs text-muted-foreground">{label}</span>
      <span className={cn("text-base font-semibold", TONES[tone])}>{value}</span>
      {hint && <span className="text-xs text-muted-foreground">{hint}</span>}
    </div>
  );
}
