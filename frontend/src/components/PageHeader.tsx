import type { ReactNode } from "react";
import { cn } from "../lib/utils";

/** The top of every page (#818): the title, an optional one-line subtitle
 * and optional actions at the right, wrapping under the title when narrow. */
export function PageHeader({
  title,
  subtitle,
  actions,
  className,
}: {
  title: ReactNode;
  subtitle?: ReactNode;
  actions?: ReactNode;
  className?: string;
}) {
  return (
    <header className={cn("flex flex-wrap items-end justify-between gap-3", className)}>
      <div className="min-w-0 space-y-0.5">
        <h1 className="text-2xl font-semibold tracking-tight">{title}</h1>
        {subtitle && <p className="text-sm text-muted-foreground">{subtitle}</p>}
      </div>
      {actions && <div className="flex flex-wrap items-center gap-3 text-sm">{actions}</div>}
    </header>
  );
}
