/* An estimated amount on the page (#556): "≈ −$95.00" — the mark, a space,
 * then the amount as formatMoney renders it with a real minus sign. The
 * scheduled transactions, the forecast, the overdue bills and the suggestion
 * headlines share it. The mark is hidden from screen readers and a visually
 * hidden "estimated" stands in for it, so assistive technology hears
 * "estimated −$95.00", never "approximately equal to". Pointing at it, focusing
 * it or tapping it says where the amount comes from, in the server's words
 * (#1901, decision 508). Text-only places (a tooltip, a chart label) use
 * formatEstimate from lib/money instead. */

import { Fragment } from "react";
import { ESTIMATE_MARK, formatMoney, typographicMinus, type MoneyOptions } from "../lib/money";
import { Hint } from "./Tooltip";

/** The "≈" an estimate starts with, read as "estimated". The space after it
 * belongs to the text that follows, so both readings keep one. */
function EstimateMark() {
  return (
    <>
      <span aria-hidden="true">{ESTIMATE_MARK}</span>
      <span className="sr-only">estimated</span>
    </>
  );
}

/** An estimated amount: "≈ −$95.00", heard as "estimated −$95.00". A missing
 * amount shows "—", unmarked, like formatMoney. `source` is the server's
 * `amount_source`, shown as it is. */
export function EstimatedAmount({
  value,
  source,
  ...options
}: { value: string | null | undefined; source?: string | null } & MoneyOptions) {
  const text = formatMoney(value, options);
  if (text === "—") return <>{text}</>;
  return (
    <Hint focusable clickToOpen text={source}>
      <span>
        <EstimateMark />
        {` ${typographicMinus(text)}`}
      </span>
    </Hint>
  );
}

/** An estimated date in a narrow column: `formatDueDate`'s words, on two lines
 * when they do not fit on one, and never broken inside the date. */
export function EstimatedDate({ text }: { text: string }) {
  return <>around <span className="whitespace-nowrap">{text}</span></>;
}

/** Server-composed text (a suggestion headline, which marks an estimated
 * amount "≈ −95.00" the same way) with each mark read as "estimated". */
export function EstimateText({ text }: { text: string }) {
  const parts = text.split(`${ESTIMATE_MARK} `);
  if (parts.length === 1) return <>{text}</>;
  return (
    <>
      {parts.map((part, i) => (
        <Fragment key={i}>
          {i > 0 && <EstimateMark />}
          {i > 0 ? ` ${part}` : part}
        </Fragment>
      ))}
    </>
  );
}
