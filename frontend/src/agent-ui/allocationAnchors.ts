import type { AllocationScope } from "../lib/allocation";
import type { ChartAnchor } from "./performanceAnchors";
import { MAX_ANCHORS, type Anchor, type PickedItem } from "./types";

/** The Allocation kind (#1345, decision 331). An anchor names the scope,
 * the "as of" day and what was picked, never a figure: Purser reads the mix
 * again when the request is sent. */
export type AllocationAnchor = Extract<Anchor, { kind: "allocation" }>;

const scoped = (scope: AllocationScope, asOf?: string) => ({
  ...(scope.account ? { account_id: scope.account } : {}),
  ...(scope.group ? { group: scope.group } : {}),
  ...(scope.tax_treatment ? { tax_treatment: scope.tax_treatment } : {}),
  ...(asOf ? { as_of: asOf } : {}),
});

/** The mix, a class of it, where each class sits, what is unclassified, or
 * one unclassified fund. */
export function allocationAnchor(
  view: AllocationAnchor["view"],
  scope: AllocationScope,
  asOf?: string,
  pick: Pick<AllocationAnchor, "asset_class" | "symbol" | "location_by"> = {},
): AllocationAnchor {
  return { kind: "allocation", view, ...scoped(scope, asOf), ...pick };
}

/** The mix over time as drawn: its scope and the dates the answer covers. */
export const assetMixChartAnchor = (scope: AllocationScope, dates: { start: string; end: string }): ChartAnchor => ({
  kind: "chart",
  chart: "asset_mix",
  ...scoped(scope),
  range: { start: dates.start, end: dates.end },
});

/** "Have Agent classify them": one anchor per unclassified fund, largest
 * first; past what a request carries, one anchor for what is unclassified,
 * which the agent reads twelve at a time. */
export function classifyItems(
  symbols: string[],
  scope: AllocationScope,
  asOf: string | undefined,
  element: HTMLElement,
): PickedItem[] {
  if (symbols.length > MAX_ANCHORS) {
    return [{ anchor: allocationAnchor("unclassified", scope, asOf), label: "Unclassified holdings", element }];
  }
  return symbols.map((symbol) => ({
    anchor: allocationAnchor("unclassified", scope, asOf, { symbol }),
    label: `${symbol} (unclassified)`,
    element,
  }));
}
