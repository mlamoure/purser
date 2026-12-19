import type { TaxSale, TaxScope } from "../lib/tax";
import type { Anchor } from "./types";

/** The Tax tab's kinds (#1346, decision 331). An anchor names the scope,
 * the tax year and what was picked, never a figure: Purser reads the tax
 * reads again when the request is sent. */
export type TaxSummaryAnchor = Extract<Anchor, { kind: "tax_summary" }>;
export type SaleAnchor = Extract<Anchor, { kind: "sale" }>;
export type TaxPart = NonNullable<TaxSummaryAnchor["part"]>;

const scoped = (scope: TaxScope, year?: number) => ({
  ...(scope.account ? { account_id: scope.account } : {}),
  ...(scope.group ? { group: scope.group } : {}),
  ...(year ? { year } : {}),
});

/** The whole tab (no part), a tile, the turning-soon card or a table's
 * totals; `view` rides with Not sold yet's table. */
export function taxAnchor(
  scope: TaxScope,
  year: number | undefined,
  part?: Exclude<TaxPart, "unsold_holding">,
  view?: TaxSummaryAnchor["view"],
): TaxSummaryAnchor {
  return { kind: "tax_summary", ...scoped(scope, year), ...(part ? { part } : {}), ...(view ? { view } : {}) };
}

/** One By holding row of Not sold yet: scoped to the row's account, so the
 * page's group is dropped. */
export function unsoldHoldingAnchor(account: string, symbol: string, year?: number): TaxSummaryAnchor {
  return { kind: "tax_summary", ...scoped({ account }, year), part: "unsold_holding", symbol };
}

/** One row of Sold in <year>: its disposition, or a sell with no
 * disposition by its event. */
export function saleAnchor(sale: Pick<TaxSale, "disposition_id" | "event_id">, year: number): SaleAnchor {
  return sale.disposition_id
    ? { kind: "sale", disposition_id: sale.disposition_id, year }
    : { kind: "sale", event_id: sale.event_id, year };
}

export type SellEstimateAnchor = Extract<Anchor, { kind: "sell_estimate" }>;

/** A "What if I sell" scenario (#1347, decision 371): the position, the
 * shares and a method or the lots named, never a figure. Purser estimates
 * again when the request is sent. */
export function sellEstimateAnchor(
  positionId: string,
  quantity: string,
  how: { method: "fifo" | "lifo" | "hifo" } | { lots: { lot_id: string; quantity: string }[] },
): SellEstimateAnchor {
  return { kind: "sell_estimate", position_id: positionId, quantity, ...how };
}
