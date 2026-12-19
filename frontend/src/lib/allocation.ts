import { keepPreviousData } from "@tanstack/react-query";
import type { components } from "../api/schema";
import { api, errorDetail } from "./api";
import type { InvestmentGroup, TaxTreatment } from "./labels";
import type { PerformanceView } from "./performance";

export type Allocation = components["schemas"]["AllocationOut"];
export type MixClass = components["schemas"]["MixClassOut"];
export type MixPart = components["schemas"]["MixPartOut"];
export type AllocationHistory = components["schemas"]["AllocationHistoryOut"];
export type MixPoint = components["schemas"]["MixPointOut"];

/** The Allocation tab's scope: all accounts, an account group, a tax type
 * or one account. */
export type AllocationScope = { group?: InvestmentGroup; account?: string; tax_treatment?: TaxTreatment };

/** GET /investments/allocation (#1345, decision 349): a scope's asset mix on
 * a day, every figure the server's. */
export const allocationQuery = (scope: AllocationScope, asOf?: string) => {
  const query = {
    ...(scope.group ? { group: scope.group } : {}),
    ...(scope.account ? { account: scope.account } : {}),
    ...(scope.tax_treatment ? { tax_treatment: scope.tax_treatment } : {}),
    ...(asOf ? { as_of: asOf } : {}),
  };
  return {
    queryKey: ["allocation", query],
    placeholderData: keepPreviousData,
    queryFn: async (): Promise<Allocation> => {
      const { data, error } = await api.GET("/investments/allocation", { params: { query } });
      if (error || !data) throw new Error(errorDetail(error));
      return data;
    },
  };
};

/** GET /investments/allocation/history (#1345, decision 349): the scope's
 * mix on the chart's days over the view's period (or its custom start), to
 * its end (the "as of" day), with today's mixes applied to past holdings. */
export const allocationHistoryQuery = (scope: AllocationScope, view: PerformanceView) => {
  const query = {
    ...(scope.group ? { group: scope.group } : {}),
    ...(scope.account ? { account: scope.account } : {}),
    ...(scope.tax_treatment ? { tax_treatment: scope.tax_treatment } : {}),
    ...(view.start ? { start: view.start } : { period: view.period }),
    ...(view.end ? { end: view.end } : {}),
  };
  return {
    queryKey: ["allocation-history", query],
    placeholderData: keepPreviousData,
    queryFn: async (): Promise<AllocationHistory> => {
      const { data, error } = await api.GET("/investments/allocation/history", { params: { query } });
      if (error || !data) throw new Error(errorDetail(error));
      return data;
    },
  };
};

/** The reads a mix shows in; a Classify write refreshes them all (the
 * `/live` notice does the same on other tabs). */
export const MIX_READS = [["holdings-portfolio"], ["allocation"], ["allocation-history"]] as const;

/** A stored mix as the classes' percents, found in an answer's parts (a
 * class's part of a security carries its weight there); null when the
 * security has no stored mix. */
export function storedMix(data: Allocation, symbol: string): Record<string, string> | null {
  const mix: Record<string, string> = {};
  for (const c of data.classes) {
    const part = c.parts.find((p) => p.symbol === symbol && p.source === "set");
    if (part) mix[c.class] = part.weight;
  }
  return Object.keys(mix).length ? mix : null;
}

/** "54.0000" -> "54", "12.5000" -> "12.5": a percent as a person types it. */
export const percentInput = (value: string) =>
  value.includes(".") ? value.replace(/0+$/, "").replace(/\.$/, "") : value;
