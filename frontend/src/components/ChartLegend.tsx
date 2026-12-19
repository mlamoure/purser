import type { ReactNode } from "react";
import { Hint } from "./Tooltip";

/** The dashed line of an investment value chart (decision 325), on the
 * Investments page, an account's Balance card and Performance tab. */
export const PUT_IN_LABEL = "Starting value plus money added";
export const PUT_IN_COLOR = "var(--color-muted-foreground)";
/** What the dashed line is, as its legend key's tooltip (#1490). */
export const PUT_IN_HINT = "The value with the market taken out: the gap above it is your gain.";

/** A legend key (#1490: charts prefer legends to sentences): a swatch in the
 * series' colour and dash, or a shaded box for a band, then its words. With
 * `hint` the key explains itself in a tooltip on hover and keyboard focus
 * (decision 210). */
export function LegendItem({
  color,
  dashed = false,
  band = false,
  hint,
  children,
}: {
  color: string;
  dashed?: boolean;
  /** A shaded area (a range), drawn as a small filled box. */
  band?: boolean;
  hint?: string;
  children: ReactNode;
}) {
  const key = (
    <span className="inline-flex items-center gap-1.5 rounded-sm">
      {band ? (
        <span aria-hidden="true" className="inline-block h-2.5 w-4 rounded-[2px]" style={{ background: color }} />
      ) : (
        <span
          aria-hidden="true"
          className="inline-block w-4 border-t-2"
          style={{ borderColor: color, borderTopStyle: dashed ? "dashed" : "solid" }}
        />
      )}
      {children}
    </span>
  );
  return hint ? (
    <Hint text={hint} focusable>
      {key}
    </Hint>
  ) : (
    key
  );
}
