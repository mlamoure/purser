import { ChevronRight } from "lucide-react";
import { Link } from "react-router-dom";
import type { components } from "../api/schema";
import { api, errorDetail } from "../lib/api";
import { formatDate } from "../lib/dates";
import { formatMoney, moneySign } from "../lib/money";
import { cn } from "../lib/utils";
import { fmtQuantity } from "../pages/Positions";

type Line = components["schemas"]["HoldingsSummaryLineOut"];
type Summary = components["schemas"]["HoldingsSummaryOut"];
export type Unvested = components["schemas"]["UnvestedOut"];

/** "12.50" -> "12.5%", "-3.00" -> "-3%": a percent the API sends at two places. */
export function pctText(value: string | null | undefined, { sign = false } = {}): string {
  if (value == null) return "—";
  const trimmed = value.includes(".") ? value.replace(/0+$/, "").replace(/\.$/, "") : value;
  return `${sign && moneySign(value) > 0 ? "+" : ""}${trimmed}%`;
}

/** A gain, green or red, with its percent beside it from `sm` up. */
export function GainText({
  amount, pct, currency, showPercentOnPhone = false,
}: {
  amount: string | null | undefined;
  pct: string | null | undefined;
  currency: string;
  showPercentOnPhone?: boolean;
}) {
  if (amount == null) return <span className="text-muted-foreground">—</span>;
  const sign = moneySign(amount);
  return (
    <span className={cn(sign > 0 && "text-success", sign < 0 && "text-destructive")}>
      {formatMoney(amount, { currency, signDisplay: "always" })}
      {pct != null && (
        <span className={cn("ml-1 text-xs", !showPercentOnPhone && "hidden sm:inline")}>{pctText(pct, { sign: true })}</span>
      )}
    </span>
  );
}

/** One account's holdings summary (#595): GET /accounts/{id}/holdings/summary. */
export const holdingsSummaryQuery = (accountId: string) => ({
  queryKey: ["holdings-summary", accountId],
  queryFn: async (): Promise<Summary> => {
    const { data, error } = await api.GET("/accounts/{account_id}/holdings/summary", {
      params: { path: { account_id: accountId } },
    });
    if (!data || error) throw new Error(errorDetail(error));
    return data;
  },
});

export const holdingLinkStyle = "font-medium text-primary underline-offset-4 hover:underline";

export function holdingPath(accountId: string, symbol: string) {
  return `/accounts/${accountId}/holdings/${encodeURIComponent(symbol)}`;
}

export function unvestedUnits(award: Unvested) {
  if (award.complete) return fmtQuantity(award.units);
  return moneySign(award.units) > 0 ? `At least ${fmtQuantity(award.units)}` : "—";
}

export function HoldingSymbol({
  accountId, line, className,
}: {
  accountId: string;
  line: Line;
  className?: string;
}) {
  return line.open_lots == null ? (
    <span className={className}>{line.symbol}</span>
  ) : (
    <Link className={`${className ?? ""} ${holdingLinkStyle}`} to={holdingPath(accountId, line.symbol)}>
      {line.symbol}
    </Link>
  );
}

export function HoldingLotCount({ line, award }: { line: Line; award?: Unvested }) {
  if (line.open_lots == null) return null;
  const unitLabel = award && (unvestedUnits(award) === "—" ? "unvested units unknown" : `${unvestedUnits(award)} unvested`);
  return (
    <div className="text-xs text-muted-foreground">
      {line.open_lots} {line.open_lots === 1 ? "lot" : "lots"}{unitLabel && ` · ${unitLabel}`}
    </div>
  );
}

export function UnvestedBlock({
  accountId, currency, awards = [],
}: {
  accountId: string;
  currency: string;
  awards?: Unvested[];
}) {
  if (awards.length === 0) return null;
  return (
    <section className="mt-3 rounded-lg bg-muted/50 px-3 py-2 text-sm" aria-label="Unvested">
      <div>
        <strong className="font-semibold">Unvested</strong>{" "}
        <span className="text-muted-foreground">· not in this total</span>
      </div>
      {awards.map((award) => (
        <div key={award.symbol} className="flex flex-wrap items-center justify-between gap-x-3">
          <span className="text-xs text-muted-foreground">
            {award.symbol} {unvestedUnits(award)} units
            {award.value != null && (award.complete || moneySign(award.units) > 0)
              ? ` ≈ ${formatMoney(award.value, { currency })} at today's price` : ""}
            {award.next_vest_date && (
              <> · next vest {formatDate(award.next_vest_date)}, {fmtQuantity(award.next_vest_units)} units</>
            )}
          </span>
          <Link className={`${holdingLinkStyle} inline-flex min-h-11 items-center gap-1`}
            to={`${holdingPath(accountId, award.symbol)}#vesting`}>
            Vesting schedule{awards.length > 1 && <span className="sr-only"> for {award.symbol}</span>}
            <ChevronRight aria-hidden="true" className="size-3.5" />
          </Link>
        </div>
      ))}
    </section>
  );
}
