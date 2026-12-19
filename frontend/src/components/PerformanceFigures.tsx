import { Hint } from "./Tooltip";
import { rateText, reasonText, toneClass, type PerfRate } from "../lib/performance";

/** A figure the server could not work out: a dash, and why on hover. */
export function Unknown({ reason }: { reason: string | null | undefined }) {
  return (
    <Hint focusable text={reasonText(reason)}>
      <span className="text-muted-foreground">—</span>
    </Hint>
  );
}

export function Rate({ rate, short = false, reason }: { rate: PerfRate | null | undefined; short?: boolean; reason?: string | null }) {
  if (rate?.value == null) return <Unknown reason={rate?.reason ?? reason} />;
  return <span className={toneClass(rate.value)}>{rateText(rate, short ? "short" : "long")}</span>;
}
