import type { InvestmentGroup } from "../lib/labels";
import type { Period } from "../lib/performance";
import type { Anchor } from "./types";

/** The holdings kinds (#1341 2c, decision 331). Each anchor names the
 * holding or the lot and what the table showed; Purser reads it again when
 * the request is sent. */
export type HoldingAnchor = Extract<Anchor, { kind: "holding" }>;
export type LotAnchor = Extract<Anchor, { kind: "lot" }>;

/** What a Holdings table shows: its scope's account group, the column
 * set ("custom" for one the person built, #1347), the period of its
 * period columns and their benchmark (null: the server's default; empty:
 * none) when the set has such columns, and the "as of" day. */
export type HoldingsShown = {
  group?: InvestmentGroup;
  columns: HoldingAnchor["columns"];
  period?: Period;
  benchmarks?: string[] | null;
  asOf?: string;
};

/** A holding: one account's (`account`), else the security across the
 * table's scope or a tax type. The period and benchmark ride only with a
 * set that shows period columns. */
export function holdingAnchor(
  symbol: string,
  shown: HoldingsShown,
  where: { account?: string; taxTreatment?: string } = {},
): HoldingAnchor {
  const performance = shown.period;
  return {
    kind: "holding",
    symbol,
    ...(where.account ? { account_id: where.account } : shown.group ? { group: shown.group } : {}),
    ...(!where.account && where.taxTreatment ? { tax_treatment: where.taxTreatment as HoldingAnchor["tax_treatment"] } : {}),
    ...(performance ? { period: shown.period } : {}),
    ...(performance && shown.benchmarks != null ? { benchmark: shown.benchmarks.slice(0, 1) } : {}),
    ...(shown.asOf ? { as_of: shown.asOf } : {}),
    columns: shown.columns,
  };
}

/** One lot of an account's holding, or with no lot its shares in no lot.
 * `benchmark` as the lots read takes it: undefined for the default,
 * "none" for none. */
export function lotAnchor(account: string, symbol: string, lot?: string | null, benchmark?: string): LotAnchor {
  return {
    kind: "lot",
    account_id: account,
    symbol,
    ...(lot ? { lot_id: lot } : {}),
    ...(benchmark == null ? {} : { benchmark: benchmark === "none" ? [] : [benchmark] }),
  };
}

/** The key a holding pin is found under: an account's holding, or the
 * security across the accounts. */
export const holdingPinKey = (symbol: string, account?: string | null) => `${account ?? "*"}|${symbol}`;
