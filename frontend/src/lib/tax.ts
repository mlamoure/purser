import { keepPreviousData } from "@tanstack/react-query";
import type { components } from "../api/schema";
import { api, errorDetail } from "./api";
import type { InvestmentGroup } from "./labels";

export type TaxSummary = components["schemas"]["TaxSummaryOut"];
export type TaxSales = components["schemas"]["TaxSalesOut"];
export type TaxSale = components["schemas"]["TaxSaleOut"];
export type TaxLot = components["schemas"]["TaxLotOut"];
export type TaxTermTotal = components["schemas"]["TaxTermTotalOut"];

/** The Tax tab's scope (#1346): all accounts, an account group or one
 * account; the server keeps the taxable ones and names the rest. */
export type TaxScope = { group?: InvestmentGroup; account?: string };

const scoped = (scope: TaxScope, year?: number) => ({
  ...(scope.group ? { group: scope.group } : {}),
  ...(scope.account ? { account: scope.account } : {}),
  ...(year ? { year } : {}),
});

/** GET /investments/tax (decision 369): the tiles, the accounts left out,
 * the lots turning long-term and the year choices. */
export const taxSummaryQuery = (scope: TaxScope, year?: number) => {
  const query = scoped(scope, year);
  return {
    queryKey: ["tax-summary", query],
    placeholderData: keepPreviousData,
    queryFn: async (): Promise<TaxSummary> => {
      const { data, error } = await api.GET("/investments/tax", { params: { query } });
      if (error || !data) throw new Error(errorDetail(error));
      return data;
    },
  };
};

/** GET /investments/tax/sales: the year's lots sold, a page at a time
 * (its totals over every page). */
export const taxSalesQuery = (scope: TaxScope, year?: number) => {
  const query = scoped(scope, year);
  return {
    queryKey: ["tax-sales", query],
    initialPageParam: undefined as string | undefined,
    queryFn: async ({ pageParam }: { pageParam: string | undefined }): Promise<TaxSales> => {
      const { data, error } = await api.GET("/investments/tax/sales", {
        params: { query: { ...query, ...(pageParam ? { cursor: pageParam } : {}) } },
      });
      if (error || !data) throw new Error(errorDetail(error));
      return data;
    },
    getNextPageParam: (last: TaxSales) => last.next_cursor ?? undefined,
  };
};

/** The year's sales as the server writes them in Form 8949 column order,
 * saved as a file (GET /investments/tax/sales.csv). */
export async function downloadSalesCsv(scope: TaxScope, year: number): Promise<void> {
  const { data, error } = await api.GET("/investments/tax/sales.csv", {
    params: { query: scoped(scope, year) },
    parseAs: "blob",
  });
  if (error || !data) throw new Error(errorDetail(error));
  const url = URL.createObjectURL(data);
  const link = document.createElement("a");
  link.href = url;
  link.download = `purser-sales-${year}.csv`;
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export type TaxUnsold = components["schemas"]["TaxUnsoldOut"];
export type TaxHolding = components["schemas"]["TaxHoldingOut"];
export type UnsoldView = TaxUnsold["view"];

/** GET /investments/tax/unsold: what is not sold yet, by holding, by lot
 * or losses only, a page at a time (its totals over every page). */
export const taxUnsoldQuery = (scope: TaxScope, view: UnsoldView) => {
  const query = { ...scoped(scope), view };
  return {
    queryKey: ["tax-unsold", query],
    initialPageParam: undefined as string | undefined,
    queryFn: async ({ pageParam }: { pageParam: string | undefined }): Promise<TaxUnsold> => {
      const { data, error } = await api.GET("/investments/tax/unsold", {
        params: { query: { ...query, ...(pageParam ? { cursor: pageParam } : {}) } },
      });
      if (error || !data) throw new Error(errorDetail(error));
      return data;
    },
    getNextPageParam: (last: TaxUnsold) => last.next_cursor ?? undefined,
  };
};

export type SellEstimate = components["schemas"]["SellEstimateOut"];
export type SellEstimateBody = components["schemas"]["SellEstimateIn"];
export type SellMethod = "fifo" | "lifo" | "hifo";

/** A refusal's own sentence (`detail.message`), else the error as text. */
export function refusalText(error: unknown): string {
  if (error && typeof error === "object" && "detail" in error) {
    const detail = (error as { detail: unknown }).detail;
    if (detail && typeof detail === "object" && "message" in detail) return String((detail as { message: unknown }).message);
  }
  return errorDetail(error);
}

/** POST /positions/{id}/sell-estimate (#1347, decision 371): what a sale
 * the person describes would draw today, at the latest close. A read: it
 * records nothing, and a refusal is shown as its sentence. */
export const sellEstimateQuery = (positionId: string, body: SellEstimateBody) => ({
  queryKey: ["sell-estimate", positionId, body],
  placeholderData: keepPreviousData,
  retry: false,
  queryFn: async (): Promise<SellEstimate> => {
    const { data, error } = await api.POST("/positions/{position_id}/sell-estimate", {
      params: { path: { position_id: positionId } },
      body,
    });
    if (error || !data) throw new Error(refusalText(error));
    return data;
  },
});
