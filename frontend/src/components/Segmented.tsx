import { cn } from "../lib/utils";

export type SegmentedOption<T extends string> = { value: T; label: string; accessibleLabel?: string };

/** The one pill switch for ranges and modes (#818): 1M 3M … All, Month Year,
 * System Light Dark. A named group of toggle buttons, the chosen one
 * `aria-pressed`, so each choice is a real button a keyboard reaches. */
export function Segmented<T extends string>({
  label,
  options,
  value,
  onChange,
  className,
}: {
  /** The group's accessible name ("Range", "View", "Appearance"). */
  label: string;
  options: readonly SegmentedOption<T>[];
  value: T;
  onChange: (value: T) => void;
  className?: string;
}) {
  return (
    <div
      role="group"
      aria-label={label}
      className={cn("flex shrink-0 gap-0.5 rounded-full bg-muted p-0.5", className)}
    >
      {options.map((option) => (
        <button
          key={option.value}
          type="button"
          aria-pressed={option.value === value}
          aria-label={option.accessibleLabel}
          onClick={() => onChange(option.value)}
          className={cn(
            "rounded-full px-2.5 py-1 text-xs font-medium text-muted-foreground transition-colors hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
            option.value === value && "bg-card text-foreground shadow-sm",
          )}
        >
          {option.label}
        </button>
      ))}
    </div>
  );
}
