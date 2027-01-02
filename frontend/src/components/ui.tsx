// shadcn-style primitives, living in-repo (the shadcn model) so the build
// stays hermetic: cva variants + tailwind-merge, no runtime UI dependency.
import * as React from "react";
import { cva, type VariantProps } from "class-variance-authority";
import { cn } from "../lib/utils";
import { Hint } from "./Tooltip";

export const buttonVariants = cva(
  "inline-flex items-center justify-center gap-2 rounded-md text-sm font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:pointer-events-none disabled:opacity-50 aria-disabled:cursor-not-allowed aria-disabled:opacity-50",
  {
    variants: {
      variant: {
        default: "bg-primary text-primary-foreground hover:opacity-90",
        outline: "border border-border bg-card hover:bg-muted",
        ghost: "hover:bg-muted",
        destructive: "bg-destructive text-destructive-foreground hover:opacity-90",
      },
      size: {
        default: "h-9 px-4 py-2",
        sm: "h-8 px-3 text-xs",
      },
    },
    defaultVariants: { variant: "default", size: "default" },
  },
);

export function Button({
  className,
  variant,
  size,
  disabled,
  disabledReason,
  onClick,
  ...props
}: React.ComponentProps<"button"> &
  VariantProps<typeof buttonVariants> & {
    /** Why the button is switched off, shown as its Hint while `disabled`
     * (#1114). A natively disabled button takes no hover or focus, so this
     * one is `aria-disabled` instead: it keeps both, a click does nothing,
     * and the reason describes it for a screen reader. */
    disabledReason?: string | null;
  }) {
  const explained = !!disabled && !!disabledReason;
  // ComponentProps carries `ref` (a plain prop in React 19), so a caller can
  // hold the button to return focus to it.
  const button = (
    <button
      className={cn(buttonVariants({ variant, size }), className)}
      disabled={explained ? undefined : disabled}
      aria-disabled={explained || undefined}
      onClick={explained ? (e) => e.preventDefault() : onClick}
      {...props}
    />
  );
  return explained ? <Hint text={disabledReason}>{button}</Hint> : button;
}

export function Input({ className, ...props }: React.ComponentProps<"input">) {
  return (
    <input
      className={cn(
        "flex h-9 w-full rounded-md border border-border bg-card px-3 py-1 text-sm shadow-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
        className,
      )}
      {...props}
    />
  );
}

export function Label({ className, ...props }: React.LabelHTMLAttributes<HTMLLabelElement>) {
  return <label className={cn("text-sm font-medium", className)} {...props} />;
}

export function Card({ className, ...props }: React.ComponentProps<"div">) {
  return (
    <div
      className={cn("min-w-0 rounded-xl border border-border bg-card p-4 sm:p-6", className)}
      {...props}
    />
  );
}

export function CardTitle({
  className,
  as: Heading = "h2",
  ...props
}: React.HTMLAttributes<HTMLHeadingElement> & { as?: "h2" | "h3" }) {
  return <Heading className={cn("mb-4 text-base font-semibold", className)} {...props} />;
}

const badgeVariants = cva(
  "inline-flex items-center whitespace-nowrap rounded-full px-2.5 py-0.5 text-xs font-medium",
  {
    variants: {
      variant: {
        default: "bg-muted text-muted-foreground",
        green: "bg-success-soft text-success",
        amber: "bg-warning-soft text-warning",
        red: "bg-destructive-soft text-destructive",
      },
    },
    defaultVariants: { variant: "default" },
  },
);

export function Badge({
  className,
  variant,
  ...props
}: React.HTMLAttributes<HTMLSpanElement> & VariantProps<typeof badgeVariants>) {
  return <span className={cn(badgeVariants({ variant }), className)} {...props} />;
}

export function Table({ className, scrollLabel, scrollClassName, scrollRef, ...props }: React.TableHTMLAttributes<HTMLTableElement> & {
  scrollLabel?: string;
  scrollClassName?: string;
  scrollRef?: React.Ref<HTMLDivElement>;
}) {
  return (
    <div ref={scrollRef} className={cn("relative min-w-0 max-w-full overflow-x-auto", scrollClassName)}
      role={scrollLabel ? "region" : undefined} aria-label={scrollLabel} tabIndex={scrollLabel ? 0 : undefined}>
      <table className={cn("w-full text-sm", className)} {...props} />
    </div>
  );
}

export function Th({ className, ...props }: React.ThHTMLAttributes<HTMLTableCellElement>) {
  return (
    <th
      className={cn("border-b border-border px-3 py-2 text-left font-medium text-muted-foreground", className)}
      {...props}
    />
  );
}

export function Td({ className, ...props }: React.TdHTMLAttributes<HTMLTableCellElement>) {
  return <td className={cn("border-b border-border px-3 py-2", className)} {...props} />;
}

export function ErrorText({ children }: { children: React.ReactNode }) {
  if (!children) return null;
  return <p role="alert" className="mt-2 text-sm text-destructive">{String(children)}</p>;
}
